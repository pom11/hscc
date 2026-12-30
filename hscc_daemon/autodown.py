"""Idle autodown/autoup — config + core state module (Phase 1).

Owns ``~/.hscc/autodown.json`` (schema in docs/design/idle-autodown.md §7)
and the pure decision helpers that later phases (2-8) build the daemon loop,
teardown, wake, and CLI on top of.

Phase 1 scope ONLY: config load/save, the single activity choke point, the
kanban idle predicate, and the unit classification table. No daemon loop, no
``cycle()``, no teardown, no wake, no CLI wiring — those are phases 2-8.

Every function here is pure or operates on an injectable path/db so it is
testable without the daemon running and without touching the real ~/.hscc or
~/.hermes.
"""

import datetime
import json
import os
from . import guard_env
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from typing import Optional

from . import board_pin
from . import hermes_import
from .daemon_ops import log
from .state import now_iso
from .desktop import send_macos_notification

# Path to the autodown state+config file. Overridden in tests via
# monkeypatch, mirroring lifecycle.WATCHDOG_BLOCK_FILE
# (hscc_daemon/lifecycle.py:124).
AUTODOWN_FILE = os.path.expanduser("~/.hscc/autodown.json")

# Atomic O_EXCL lockfile guarding the teardown/autoup critical sections (§8
# double-teardown row). Only ONE teardown OR autoup may run at a time — they
# are mutually exclusive, not just teardown-vs-teardown. A second caller
# returns a ``busy`` result instead of proceeding concurrently. Overridden in
# tests via monkeypatch, mirroring AUTODOWN_FILE.
AUTODOWN_LOCK = os.path.expanduser("~/.hscc/autodown.lock")

# Default configuration (docs/design/idle-autodown.md §7). C5: OFF by default.
# A new file starts disabled; the file is created when autodown is first
# enabled.
DEFAULT_CONFIG = {
    "enabled": False,            # C5: OFF by default
    "idle_minutes": 10,          # default 10; 0 = only via explicit wake
    "state": "up",               # one of: up | waking | down | error
    "last_activity_iso": None,   # advanced by every activity source (§1d)
    "down_since": None,
    "wake_source": None,
    "wake_at": None,
    # First ~120 chars of the message that triggered the current wake (set by
    # the activity probe, quoted by the wake-complete notice §4). Cleared on
    # wake success like the other wake bookkeeping.
    "wake_trigger_text": None,
    "cancel_requested": False,
    "reason": "",
    # Set when autodown was armed with --force despite active Hermes cron jobs
    # (feat t_2b711a94 §7). ``force_armed`` is True only when the operator
    # explicitly overrode the cron-abort guard; ``force_armed_overrides`` holds
    # the names of the jobs that existed at the moment of arming. Surfaced by
    # ``hscc autodown status`` so the operator can always see WHY it is armed
    # despite scheduled jobs.
    "force_armed": False,
    "force_armed_overrides": [],
}

# Statuses that are terminal/parked — the only ones that do NOT count as live
# or imminent work. Derived from the exclusion list in hscc.py:112 (done,
# review, archived, blocked) with ``review`` removed: a card awaiting review is
# work a reviewer is about to pick up (design §1a), so it counts as active.
# Everything else (running, ready, review, qa, in_progress, todo, scheduled,
# triage, ...) is treated as conservative-active: "any ambiguous state counts
# as work" (§1a). Missing/unknown statuses are NOT terminal and therefore count
# as active (fail-safe — never tear down on a signal we can't positively clear).
TERMINAL_STATUSES = frozenset({"done", "archived", "blocked"})


def load_config():
    """Load ``~/.hscc/autodown.json``, failing closed to the disabled default.

    Fail-closed (C5, §8 "config corrupt"): an absent file, unreadable file, or
    corrupt/invalid JSON is treated as DISABLED (``enabled: False``), never as
    enabled — a corrupt config can never cause a teardown. The returned dict
    is always a valid, complete config.
    """
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(AUTODOWN_FILE) as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return cfg
    if not isinstance(data, dict):
        return cfg
    # Merge over the defaults so a partial file (or a hand-edited one with a
    # field removed) still yields a complete config. Absent/invalid values
    # fall back to the default — never to enabled.
    for key, default in DEFAULT_CONFIG.items():
        cfg[key] = data.get(key, default)
    return cfg


def save_config(cfg):
    """Persist ``cfg`` to ``~/.hscc/autodown.json`` atomically.

    Writes to a temp file then ``os.replace`` so a crash mid-write can never
    leave a corrupt (partially-written) config that would then fail closed and
    confuse the operator. Reuses the exact atomic pattern of
    state.write_state (hscc_daemon/state.py:31-35) and
    lifecycle.save_watchdog_block (hscc_daemon/lifecycle.py:143-146).

    Hardening: the dict on disk is ALWAYS the complete §7 schema. ``cfg`` is
    merged over ``DEFAULT_CONFIG`` and only the merged result is persisted, so
    a partial dict (from a patched loader, a hand-edit, or a future caller)
    can never write a config file missing keys. ``DEFAULT_CONFIG`` is copied
    fresh each call so the caller's dict is not mutated.
    """
    merged = dict(DEFAULT_CONFIG)
    merged.update(cfg)
    os.makedirs(os.path.dirname(AUTODOWN_FILE) or ".", exist_ok=True)
    tmp = AUTODOWN_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(merged, f, indent=2, default=str)
    os.replace(tmp, AUTODOWN_FILE)


def record_activity(source):
    """Advance the idle timer: set ``last_activity_iso`` to now (UTC ISO 8601).

    The single choke point every activity source (§1d) calls. Recorded in the
    config file on disk. Safe to call when the config file does not exist yet:
    load_config() returns the disabled default, and we persist it (still
    disabled) with the timestamp advanced rather than crashing.
    """
    cfg = load_config()
    cfg["last_activity_iso"] = now_iso()
    cfg["wake_source"] = source
    save_config(cfg)
    return cfg


# ---------------------------------------------------------------------------
# Hermes cron job source of truth (feat t_2b711a94 §7)
# ---------------------------------------------------------------------------
# Hermes scheduled jobs fire on a clock and (some) are written expecting a
# healthy GPU serving layer. Arming autodown while such a job is active is the
# conflict this feature makes explicit, so ``hscc autodown enable`` reads
# Hermes' OWN source of truth for scheduled jobs and aborts when any are
# active (unless force-armed).
#
# We read the ON-DISK store ``~/.hermes/cron/jobs.json`` rather than shelling
# out to ``hermes cron list``. Investigated on this host (2026-08-26): the
# ``hermes`` binary resolves a profile whose cron view returns "No scheduled
# jobs" even though jobs.json clearly holds 2 active jobs (hscc-dep-watcher,
# hscc-escalate-watcher) plus 9 paused ones. The CLI is therefore NOT a
# reliable interface here — jobs.json _is_ the source of truth the cron engine
# actually schedules from. Fail-closed: an unreadable OR absent jobs.json
# yields ``CRON_UNREADABLE`` so the caller aborts on "cannot determine" —
# never arm on a signal we cannot verify.
CRON_JOBS_FILE = os.path.expanduser("~/.hermes/cron/jobs.json")

# Sentinel returned by ``list_active_cron_jobs`` when the cron config is
# unreadable or absent ⇒ "cannot determine". The CLI must NOT arm on it.
CRON_UNREADABLE = "<unreadable>"


def cron_job_is_cpu_only(job):
    """True iff a job is DEMONSTRABLY CPU-only — needs no GPU model.

    CPU-only is positively asserted ONLY when BOTH ``no_agent`` is true AND
    ``model`` is *explicitly* null (``no_agent: true`` with ``model: null``
    present — feat t_c94f8b8c). A `no_agent` script watchdog with no model
    never touches the GPU serving layer, so autodown powering the fleet down
    cannot break it — it must NOT block arming.

    Anything else — a real ``model``, ``no_agent`` false or absent, or a
    ``model`` key that is missing/absent (not positively null) — is NOT
    CPU-only ⇒ model-requiring (fail-safe). The CLI aborts on a model-
    requiring job rather than arming on a signal it cannot verify, so an
    ambiguous job is treated as needing the serving layer.
    """
    return (bool(job) and job.get("no_agent") is True
            and "model" in job and job["model"] is None)


def list_active_cron_jobs(jobs_file=None):
    """Return ACTIVE Hermes cron jobs, or ``CRON_UNREADABLE`` if undeterminable.

    Reads ``~/.hermes/cron/jobs.json`` — Hermes' on-disk source of truth for
    scheduled jobs — and returns a list of dicts for the jobs that are ACTIVE,
    each ``{id, name, schedule_display, next_run_at, no_agent, model,
    cpu_only}``. Only active/enabled jobs count: a paused/disabled job cannot
    fire and poses no scheduling conflict. ``jobs_file`` is injectable so
    tests never touch the real store.

    ``cpu_only`` is the computed classification (``cron_job_is_cpu_only``):
    True only for demonstrably CPU-side watchdogs (``no_agent: true`` AND
    ``model: null``). The CLI uses it to separate jobs that ACTUALLY need the
    serving layer (abort-able blockers) from CPU-only ones that are merely
    informational. ``no_agent`` and ``model`` are carried through so the
    caller can see the raw fields behind the classification.

    Fail-closed: an unreadable OR absent OR malformed jobs.json (non-dict, or
    ``jobs`` not a list) yields ``CRON_UNREADABLE`` — never an empty list — so
    the caller can abort on "cannot determine" instead of arming on a signal
    it could not verify.
    """
    p = os.path.expanduser(jobs_file or CRON_JOBS_FILE)
    try:
        with open(p) as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return CRON_UNREADABLE
    jobs = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(jobs, list):
        return CRON_UNREADABLE
    active = []
    for j in jobs:
        if not isinstance(j, dict) or not j.get("enabled"):
            continue  # disabled/paused jobs neither fire nor conflict
        sch = j.get("schedule") if isinstance(j.get("schedule"), dict) else {}
        active.append({
            "id": j.get("id"),
            "name": j.get("name") or j.get("id"),
            "schedule_display": j.get("schedule_display")
                or sch.get("display") or sch.get("expr"),
            "next_run_at": j.get("next_run_at"),
            "no_agent": j.get("no_agent"),
            "model": j.get("model"),
            "cpu_only": cron_job_is_cpu_only(j),
        })
    return active


def list_all_cron_jobs(jobs_file=None):
    """Return ALL Hermes cron jobs (active AND paused), or ``CRON_UNREADABLE``.

    Read-only sibling of :func:`list_active_cron_jobs`: it reads the same
    ``~/.hermes/cron/jobs.json`` source of truth but does NOT filter to
    active/enabled jobs. A scheduled-jobs roster view wants the whole
    population — active and paused alike — each tagged with its current
    ``enabled``/``state`` so the client can colour the roster, plus each
    job's last-run outcome.

    Returns a list of dicts, one per job in file order, each:
      ``{id, name, schedule_display, enabled, state, next_run_at,
        last_run_at, last_status, last_error}``
    — a 1:1 mapping onto the on-disk ``jobs.json`` fields for the fields the
    contract needs; nothing is derived or invented. ``name`` falls back to
    ``id``, and ``schedule_display`` falls back to the schedule expr's display
    (mirroring ``list_active_cron_jobs``) so a sparse record is still usable.

    ``enabled`` is the job's boolean gate and ``state`` the string
    (``scheduled`` | ``paused``) — carried through as-is from the store.

    Fail-closed, same as its sibling: absent/unreadable/malformed jobs.json
    yields ``CRON_UNREADABLE`` — never an empty list — so the caller can tell
    \"no jobs\" from \"cannot determine\".
    """
    p = os.path.expanduser(jobs_file or CRON_JOBS_FILE)
    try:
        with open(p) as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return CRON_UNREADABLE
    jobs = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(jobs, list):
        return CRON_UNREADABLE
    out = []
    for j in jobs:
        if not isinstance(j, dict):
            continue
        sch = j.get("schedule") if isinstance(j.get("schedule"), dict) else {}
        out.append({
            "id": j.get("id"),
            "name": j.get("name") or j.get("id"),
            "schedule_display": j.get("schedule_display")
                or sch.get("display") or sch.get("expr"),
            "enabled": j.get("enabled"),
            "state": j.get("state"),
            "next_run_at": j.get("next_run_at"),
            "last_run_at": j.get("last_run_at"),
            "last_status": j.get("last_status"),
            "last_error": j.get("last_error"),
        })
    return out


#: Cached registry read: ``(path, mtime_ns, size) -> (boards, error)``. A
#: monitor tick runs every few seconds, but the registry changes when a human
#: registers a project, so cache by the file identity rather than by time.
_REGISTERED_BOARDS_CACHE: dict = {}


def _registry_module():
    """The flightdeck registry module, or ``None`` when it cannot be loaded.

    Prefer an importable ``flightdeck.core.registry`` (the installed layout) and
    fall back to the sibling ``hscc-project/`` checkout (the repo layout). The
    module itself owns name/board parsing, so this never re-implements it.
    """
    try:
        from flightdeck.core import registry as _registry  # type: ignore
        return _registry
    except Exception:  # noqa: BLE001 — fall through to the sibling checkout
        pass
    import importlib.util

    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates = (
        os.path.join(here, "hscc-project", "flightdeck", "core", "registry.py"),
        os.path.expanduser(
            "~/.hermes/plugins/hscc-project/flightdeck/core/registry.py"),
    )
    path = next((p for p in candidates if os.path.isfile(p)), None)
    if path is None:
        return None
    try:
        spec = importlib.util.spec_from_file_location(
            "hscc_flightdeck_registry_boards", path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        # dataclasses look the module up by name while executing, so register
        # it BEFORE exec_module (same rule verify._load_registry_projects uses).
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        return mod
    except Exception:  # noqa: BLE001 — reported as an error by the caller
        return None


def registered_board_names(registry_path=None):
    """``(board_slugs, error)`` for the projects in the flightdeck registry.

    ``board_slugs`` is the set of Hermes board slugs that belong to a REGISTERED
    project (``Project.board``). A board with no registry entry is not part of
    any card/kanban surface: it is an orphan sqlite file, not a project board.

    Returns ``(set(), reason)`` when the registry cannot be read, so callers can
    surface the failure instead of silently treating every board as unregistered.
    An empty registry is ``(set(), None)`` — no projects means no project boards.
    """
    mod = _registry_module()
    if mod is None:
        return set(), "flightdeck project registry module not found"
    path = registry_path or os.environ.get("FLIGHTDECK_REGISTRY")
    try:
        resolved = str(mod._resolve_registry_path(path))
        st = os.stat(resolved)
        stamp = (resolved, st.st_mtime_ns, st.st_size)
    except Exception:  # noqa: BLE001 — missing file is an empty registry
        stamp = None
    if stamp is not None:
        cached = _REGISTERED_BOARDS_CACHE.get(stamp)
        if cached is not None:
            return cached
    try:
        projects = mod.load_registry(path)
    except Exception as exc:  # noqa: BLE001 — malformed registry is reported
        return set(), f"project registry unreadable: {exc}"
    boards = {
        str(p.board).strip()
        for p in projects
        if getattr(p, "board", None) and str(p.board).strip()
    }
    result = (boards, None)
    if stamp is not None:
        _REGISTERED_BOARDS_CACHE.clear()
        _REGISTERED_BOARDS_CACHE[stamp] = result
    return result


def _enum_board_names(kanban_db, registered_only: bool = False):
    """The ordered list of board names to scan — the SINGLE enumeration.

    Shared by BOTH ``_has_active_work`` (the idle predicate / C3 interlock) and
    ``list_stale_tasks`` so the boards "that block autodown" are EXACTLY the
    boards "that stale lists". A divergence between the two would be its own
    bug (§ board hygiene is load-bearing for autodown), so there is one code
    path for enumeration, not two.

    Returns ``(boards, multi)``:
    - ``boards`` is a list of slug strings (the legacy flat DB as ``None``).
      A lib that does NOT expose ``list_boards`` (minimal injected lib /
      back-compat) resolves to ``[None]`` — the single default board.
    - ``multi`` is True when the lib enumerates boards (so callers must pass
      ``board=`` to ``connect_closing``), False for the single-board legacy
      shape (``connect_closing()`` with no board).

    ``registered_only=True`` narrows the list to boards owned by a registered
    flightdeck project (``hscc project list``). The autodown idle predicate is
    deliberately NOT narrowed: it must still refuse teardown while an orphan
    board holds work. Card/kanban READ surfaces pass the flag so a widget can
    never show an unregistered ``default``/``myproj`` sqlite file as a project
    board.

    Raises on enumeration failure; the caller decides how to fail (autodown
    fails safe to active, stale reports it).
    """
    multi = hasattr(kanban_db, "list_boards")
    if not multi:
        boards = [None]
    else:
        boards = [str(e["slug"]) for e in kanban_db.list_boards()] or [None]
    if registered_only:
        allowed, err = registered_board_names()
        if err:
            raise RuntimeError(err)
        boards = [b for b in boards if (b if b else "default") in allowed]
    return boards, multi


#: Slug the legacy flat DB answers to (hermes' own ``DEFAULT_BOARD``). Kept as a
#: module constant so :func:`board_db_paths` never has to import hermes just to
#: name the one board that is guaranteed to exist.
DEFAULT_BOARD_NAME = "default"


def board_db_paths(kanban_db=None, *, include_archived: bool = False,
                   quiet: bool = False) -> dict:
    """``{slug: kanban.db path}`` for every board — the PATH view of the seam.

    GAP-C-1 (audit C). ``_enum_board_names`` is the SINGLE enumeration, and
    every consumer so far could work with NAMES: it hands a slug to
    ``kanban_db.connect_closing(board=...)`` and lets hermes resolve the file.
    The one consumer that cannot is ``orch_waker``, which must NOT go through
    ``connect_closing`` (that opens read-write and runs schema-init/migrations;
    the waker's purity contract forbids mutating a board, so it opens
    ``file:...?mode=ro`` URIs itself) and therefore needs the DB *path* of each
    board. A name-only seam pushed that consumer to listdir ``kanban/boards/``
    and re-derive hermes' path rules — i.e. a second enumeration. So the seam
    gains the path view here and the waker calls it; there is still exactly one
    enumeration, and no hscc module globs ``kanban/boards`` again.

    Where the rules live: enumeration is ``_enum_board_names`` (hermes
    ``list_boards``), and each board's file comes from hermes' own
    ``kanban_db_path(board=...)`` — which is what keeps ``default`` at the
    legacy ``<root>/kanban.db`` while a ``default`` *directory* stays
    metadata-only. A lib that predates ``kanban_db_path`` falls back to the
    ``db_path`` hermes already puts on every ``list_boards`` entry. hscc never
    re-derives a path.

    ``include_archived`` defaults to False: ``remove_board(archive=True)`` (or
    ``update_board_metadata(archived=True)``) flags a board in its
    ``board.json``, and hermes surfaces that flag as ``entry["archived"]`` —
    exactly how hermes' own ``list_boards(include_archived=False)`` drops it.
    The flag is filtered HERE rather than by passing hermes the keyword, so the
    seam keeps one calling convention (``list_boards()`` with no args, like
    :func:`_enum_board_names`) and works unchanged against a lib that predates
    the keyword or an injected fake that does not take it. An entry with no
    ``archived`` key is a live board.

    FAILS CLOSED to ``{}`` — the opposite of ``_has_active_work``'s fail-safe to
    True, and for a reason worth stating: this function reports *which boards
    exist*, it does not decide anything. ``{}`` means "I could not enumerate",
    NOT "there are no boards", and callers that would take an action on a board
    must treat it as unevaluable (the waker skips the scan and stamps itself
    ``ok: False`` so doctor/verify see a degraded waker instead of a healthy
    one that quietly stopped watching). The unreachable-lib reason is recorded
    in ``_KANBAN_LOAD`` (surfaced by ``hscc autodown status``) via
    :func:`_load_kanban_db_or_default` itself.

    A lib that raises mid-enumeration propagates — same posture as
    :func:`_enum_board_names`: the caller decides how to fail.
    """
    if kanban_db is None:
        kanban_db = _load_kanban_db_or_default(quiet=quiet)
    if kanban_db is None:
        return {}
    if hasattr(kanban_db, "list_boards"):
        entries = list(kanban_db.list_boards())
    elif include_archived:
        return {}
    else:
        # Minimal injected lib (back-compat shape of _enum_board_names): the one
        # board hermes always reports. Named explicitly rather than left as
        # ``None`` so the resolver below takes ``default``'s legacy path
        # deterministically — ``kanban_db_path(board=None)`` would honour
        # ``HERMES_KANBAN_DB``, which pins a *worker's* board and must never
        # steer which boards the waker scans.
        entries = [{"slug": DEFAULT_BOARD_NAME}]
    resolve = getattr(kanban_db, "kanban_db_path", None)
    out: dict = {}
    for entry in entries:
        if not include_archived and entry.get("archived"):
            continue
        slug = entry.get("slug")
        path = None
        if resolve is not None:
            # t_b014c2b8: hermes resolves a worker's HERMES_KANBAN_DB ahead of
            # this board= argument, so a naive call hands every slug the SAME
            # pinned file — exactly what the comment above forbids. Asking the
            # guard keeps hermes as the only path authority (it asks hermes'
            # resolver twice, with and without the pin) and drops the pin for
            # this resolution when it would outrank the slug we enumerated.
            try:
                path = board_pin.resolve_board_db_path(kanban_db, slug)
            except Exception:  # pragma: no cover — resolver is pure path math
                path = None
        if not path:
            path = str(entry.get("db_path") or "")
        if path:
            out[str(slug) if slug else DEFAULT_BOARD_NAME] = path
    return out


def _has_active_work(kanban_db=None):
    """True if ANY live/imminent kanban task exists across ALL boards.

    The idle predicate of design §1a. True ⇒ NOT idle ⇒ never tear down. False
    only when every board is genuinely quiet (every task is in a terminal/parked
    status: done / archived / blocked).

    Real work lives in PER-BOARD databases (``<root>/kanban/boards/<slug>/``),
    NOT just the legacy flat ``<root>/kanban.db``. So this scans every board,
    using Hermes' own ``kanban_db.list_boards()`` to enumerate them — the same
    seam flightdeck/core/kanban.py::list_boards uses, resolving ``default``
    (the legacy flat DB) plus every per-board DB. We never hardcode a glob
    over ``boards/``; enumeration is owned by Hermes.

    ``kanban_db`` is an injectable Hermes kanban library (exposing
    ``list_boards()`` and a ``connect_closing(board=...)`` context manager that
    yields a sqlite connection), so tests never touch the real ~/.hermes. When
    omitted it imports ``hermes_cli.kanban_db`` lazily (same logic path as
    flightdeck/core/kanban.py::_load_kanban_db). A minimal injected lib that
    only exposes ``connect_closing()`` (no ``list_boards``) is treated as a
    single (default) board — back-compat for older callers/tests.

    Fail-safe direction is preserved everywhere: any board we cannot read, or
    the lib we cannot reach ⇒ True (never tear down on an unverifiable signal).
    Unreadable boards are surfaced + logged via ``_note_kanban_unavailable``.
    Cost: one ``LIMIT 1`` per board, short-circuiting on the first hit — this
    runs every 30s in the daemon loop.
    """
    if kanban_db is None:
        kanban_db = _load_kanban_db_or_default()
    if kanban_db is None:
        # Could not reach Hermes' kanban lib — fail safe, do not consider idle.
        _note_blocking(_UNREADABLE_BOARD)
        return True

    try:
        boards, multi = _enum_board_names(kanban_db)
    except Exception as e:
        # Could not even enumerate boards — fail safe + surface it.
        _note_blocking(_UNREADABLE_BOARD)
        _note_kanban_unavailable(
            f"could not enumerate kanban boards: {e}")
        return True

    for board in boards:
        if _board_has_active_work(kanban_db, board, multi):
            return True
    _note_blocking(None)
    return False


def _board_has_active_work(kanban_db, board, multi):
    """LIMIT-1 probe of ONE board; returns True iff it holds live work.

    Records the blocking board for ``hscc autodown status``. Any exception
    (unreadable/missing DB) ⇒ True (fail-safe: never tear down on a signal we
    could not verify) AND is recorded + logged once via
    ``_note_kanban_unavailable`` so status surfaces the unreadable board's
    reason the same way the unreachable-kanban case already is.
    """
    try:
        # t_b014c2b8: this is the idle predicate — reading only the pinned board
        # here can answer "quiet" while another board holds work, so the read
        # must be the board named, not the one the env pins. mode stays "read":
        # this probe never writes and must keep failing safe on any error.
        with board_pin.open_board(kanban_db, board, multi=multi) as conn:
            row = _probe_active(conn)
    except Exception as e:
        label = board if board else "default"
        _note_kanban_unavailable(f"board {label!r} unreadable: {e}")
        # Unreadable board is a fail-safe blocker. Name it — status also
        # carries the "unreadable" reason via kanban_check_state.
        _note_blocking(label)
        return True
    if row is not None:
        _note_blocking(board if board else "default")
        return True
    return False


def _probe_active(conn):
    """Cheap active-work probe for one board connection.

    ``LIMIT 1`` so we never scan a whole table, and short-circuit is left to
    the caller (it stops probing the moment this returns a hit).
    """
    return conn.execute(
        "SELECT 1 FROM tasks "
        "WHERE status IS NULL "
        "   OR status NOT IN ('done', 'archived', 'blocked') "
        "LIMIT 1"
    ).fetchone()


def _all_non_terminal(conn):
    """All non-terminal tasks in ONE board connection, oldest first.

    Matches the exact active-set predicate ``_probe_active`` uses (§: the set
    "that blocks autodown" is exactly the set "that stale lists"), so a task
    the C3 interlock treats as work is precisely a task ``stale`` surfaces.
    ``created_at`` is the epoch integer the real schema stores (kanban_db.py
    tasks table); NULL/missing values are handled by the caller's age
    computation.
    """
    return conn.execute(
        "SELECT id, title, assignee, status, created_at FROM tasks "
        "WHERE status IS NULL "
        "   OR status NOT IN ('done', 'archived', 'blocked') "
        "ORDER BY created_at"
    ).fetchall()


# Default ``--older-than`` for ``hscc kanban stale``: a card untouched for a
# week is genuinely forgotten, not active work (documented in kanban_cli).
DEFAULT_STALE_DAYS = 7


def list_stale_tasks(kanban_db=None, now=None, board=None,
                     older_than: Optional[int] = DEFAULT_STALE_DAYS,
                     registered_only: bool = False):
    """Return every non-terminal task across ALL boards, oldest first.

    The data behind ``hscc kanban stale``. It REUSES the exact board
    enumeration ``_has_active_work`` does — ``_load_kanban_db_or_default`` +
    ``_enum_board_names`` — rather than writing a second one, so the boards
    "that block autodown" are identical to the boards "that stale lists". This
    is the whole point: stale exists to surface the cards the C3 interlock is
    being blocked by.

    Returns ``{boards: [slug...], tasks: [{board, id, status, assignee,
    age_days, title}...], errors: [str...]}``. ``age_days`` is whole days
    since ``created_at`` (0 for NULL/missing timestamps). ``tasks`` is sorted
    oldest-first (largest ``age_days`` first, ties by board then id).
    Unreadable boards never crash the listing: they are appended to
    ``errors`` ("reported, does not crash") and the scan continues.

    ``board`` optionally restricts to a single board slug (used by
    ``hscc autodown status`` to name the blocking board's specific tasks);
    ``None`` scans all. ``older_than`` filters to tasks at least that many
    days old (inclusive floor); pass ``None``/0 to disable the filter and
    list every non-terminal task. ``now`` + ``kanban_db`` are injectable for
    tests (defaults to the real lib and current UTC).
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if kanban_db is None:
        kanban_db = _load_kanban_db_or_default()
    result = {"boards": [], "tasks": [], "errors": []}
    if kanban_db is None:
        # Cannot even reach the kanban lib — report it, nothing listed.
        reason = _KANBAN_LOAD.get("reason") or "kanban lib unreachable"
        result["errors"].append(reason)
        return result
    try:
        boards, multi = _enum_board_names(
            kanban_db, registered_only=registered_only)
    except Exception as e:
        result["errors"].append(f"could not enumerate kanban boards: {e}")
        return result
    for b in boards:
        label = b if b else "default"
        if board is not None and label != board:
            continue
        result["boards"].append(label)
        try:
            # t_b014c2b8: same guard as _board_has_active_work — this is the
            # listing of that same board set, and the two must agree (see the
            # single-enumeration contract in the docstring).
            # Read-only door: a listing must work under the brew venv, which
            # has no hermes_state for connect_closing()'s preflight.
            with board_pin.open_board_ro(kanban_db, b, multi=multi) as conn:
                rows = _all_non_terminal(conn)
        except Exception as e:
            result["errors"].append(f"board {label!r} unreadable: {e}")
            continue
        for r in rows:
            created_at = r["created_at"]
            age_days = _age_days(created_at, now)
            if older_than is not None and 0 < older_than and age_days < older_than:
                continue
            result["tasks"].append({
                "board": label,
                "id": r["id"],
                "status": r["status"],
                "assignee": r["assignee"],
                "age_days": age_days,
                "title": r["title"],
            })
    result["tasks"].sort(
        key=lambda t: (t["board"], t["id"]))
    result["tasks"].sort(key=lambda t: t["age_days"], reverse=True)
    return result


def _age_days(created_at, now):
    """Whole days between ``created_at`` (epoch int) and ``now`` (aware dt)."""
    if not created_at:
        return 0
    try:
        created = datetime.datetime.fromtimestamp(
            created_at, datetime.timezone.utc)
        return max(0, int((now - created).total_seconds() // 86400))
    except (ValueError, TypeError, OSError, OverflowError):
        return 0


def archive_stale_task(task_id, kanban_db=None):
    """Archive exactly ONE task by id, across all boards.

    Reuses the SAME board enumeration as ``_has_active_work`` /
    ``list_stale_tasks`` (``_load_kanban_db_or_default`` +
    ``_enum_board_names``) — never a second seam. Never bulk-archives: this
    takes a single ``task_id`` and archives at most one task. Closing a task
    is a judgement call, so it is never done automatically or in bulk; the
    operator names the id explicitly.

    Returns ``(label, True)`` on success (``label`` = board the task lives
    on), or ``(None, False)`` if the task was not found on any readable board.
    An unreadable board during the search is a "cannot say" for that board —
    it is skipped and we keep scanning, so a genuinely-not-found id returns
    ``(None, False)`` and the CLI reports the clear unknown-id error. Reuses
    ``_load_kanban_db_or_default`` + ``_enum_board_names``.
    """
    if kanban_db is None:
        kanban_db = _load_kanban_db_or_default()
    if kanban_db is None:
        raise RuntimeError(_KANBAN_LOAD.get("reason") or "kanban lib unreachable")
    try:
        boards, multi = _enum_board_names(kanban_db)
    except Exception as e:
        raise RuntimeError(f"could not enumerate kanban boards: {e}")
    for b in boards:
        label = b if b else "default"
        try:
            # t_b014c2b8: this UPDATE is a write, and task ids are per-board —
            # scanning under a worker's HERMES_KANBAN_DB would archive a
            # DIFFERENT board's card with the same id while reporting the board
            # we named. Writes are never scrubbed: the guard refuses, naming
            # both values, and the refusal must not be swallowed by the
            # keep-scanning handler below (that one is for unreadable boards).
            with board_pin.open_board(kanban_db, b, multi=multi,
                                      mode="write") as conn:
                found = _archive_one(conn, task_id)
        except board_pin.BoardPinConflict:
            raise
        except Exception:
            # Unreadable board — cannot say the id is (not) here; keep scanning
            # the other boards so a not-found result is only returned after
            # every READABLE board has been checked.
            continue
        if found:
            return label, True
    return None, False


def _archive_one(conn, task_id):
    """``UPDATE tasks SET status='archived' WHERE id=?``; True if it hit one row.

    Commits explicitly so the archive persists regardless of the connection's
    isolation mode — the real hermes_cli.kanban_db `_sqlite_connect` uses
    autocommit (isolation_level=None), but an injected/test connection may not;
    an uncommitted UPDATE would be rolled back when connect_closing closes the
    connection. A commit on an autocommit connection is a harmless no-op, so
    calling it unconditionally is safe everywhere.
    """
    cur = conn.execute(
        "UPDATE tasks SET status='archived' WHERE id=? AND status!='archived'",
        (task_id,),
    )
    committed = cur.rowcount == 1
    conn.commit()
    return committed


# Nominal location of the Hermes agent source tree, which holds
# ``hermes_cli/kanban_db.py``. Mirrors flightdeck/core/kanban.py:77
# (``_HERMES_AGENT_PATH``) and lifecycle.py:62 / install.py:88,102 which build
# the same ``~/.hermes/hermes-agent`` tree. Overridable via env so unusual
# installs and tests can point at it (same override flightdeck respects).
_HERMES_AGENT_PATH = "~/.hermes/hermes-agent"

# Last outcome of resolving the Hermes kanban library. Surfaced by
# ``hscc autodown status`` so an operator is never left wondering why the
# kanban interlock never clears. ``ok`` is None until first resolution, then
# True/False; ``reason`` describes a failure; ``warned`` guards the
# once-per-process log (not one line per daemon tick).
_KANBAN_LOAD = {"ok": None, "reason": "", "warned": False}

# Sentinel recorded as the "blocking board" when the kanban interlock is
# active but we cannot say which board (unreachable lib / unenumerable boards /
# unknown). Surfaced by ``hscc autodown status`` as "blocked by: kanban work
# (board unknown)".
_UNREADABLE_BOARD = "<unknown>"

# Which board's live work is CURRENTLY keeping the interlock active, i.e. the
# signal that (last) blocked teardown. ``blocking`` is a board slug (``default``
# for the legacy flat DB) or ``_UNREADABLE_BOARD`` when we couldn't evaluate;
# None when nothing blocks. Read by ``kanban_blocking_board`` so ``hscc
# autodown status`` can name the blocking signal instead of showing a bare
# ``state: up`` that hides whether autodown is healthy-waiting or stuck on an
# interlock.
_KANBAN_WORK = {"blocking": None}


def _note_blocking(board):
    """Record which board's work is blocking teardown (or None if none)."""
    _KANBAN_WORK["blocking"] = board


def kanban_blocking_board():
    """Return the slug blocking teardown right now, or None.

    Read by ``hscc autodown status`` to name WHICH signal is keeping the
    interlock active (e.g. ``'hscc'``). Returns ``_UNREADABLE_BOARD`` when the
    interlock is active for an unverifiable reason. After a clean pass with no
    live work it returns None (autodown is healthy-and-waiting). Only
    populated in the process that ran ``_has_active_work``.
    """
    return _KANBAN_WORK["blocking"]


def _note_kanban_unavailable(reason, quiet=False):
    """Record that the kanban interlock is unevaluable and log it ONCE.

    Updates the module-level ``_KANBAN_LOAD`` so ``hscc autodown status`` can
    show the truth, and emits a single WARN log line (not one per daemon
    tick) via ``daemon_ops.log``. Does not raise — the caller still fails
    safe (the interlock stays active).

    ``quiet=True`` still RECORDS the state (the memo is the fact; the log
    line is one consumer's presentation of it) but skips the log write —
    for pure read-only observers like ``hscc verify``'s waker row, which
    renders the verdict itself and must not write ``~/.hscc/daemon.log`` as
    a side effect of LOOKING (t_cc7b6023's sealed-home pin: verify rows
    never write the home; a WARN-on-look from a shared read would let every
    future observer re-open that hole per consumer).
    """
    _KANBAN_LOAD["ok"] = False
    _KANBAN_LOAD["reason"] = reason
    if not _KANBAN_LOAD["warned"] and not quiet:
        _KANBAN_LOAD["warned"] = True
        try:
            _kanban_warn(f"Autodown kanban interlock unevaluable: {reason}")
        except Exception:
            pass  # logging must never break the fail-safe


def _load_kanban_db_or_default(quiet=False):
    """Import Hermes' ``hermes_cli.kanban_db`` lazily, or None on failure.

    Kept in its own function so ``_has_active_work`` (and this module) never
    depend on Hermes being installed at import time, and so tests can inject.
    Resolves the Hermes runtime dir and puts it on ``sys.path`` "only for the
    duration of this one import" — mirroring flightdeck/core/kanban.py:86-111
    — because ``hermes_cli`` lives under ~/.hermes/hermes-agent and is never
    on the daemon's ``sys.path``. Honours ``HOME`` (via expanduser) and the
    ``HERMES_AGENT_PATH`` override the way flightdeck does.

    The window is not hand-rolled here: :func:`hermes_import.agent_tree_on_path`
    opens it and restores ``sys.path`` in its ``finally``, so this sentence and
    the code cannot drift apart (t_8eafef82 — the version of this function that
    promised the sentence and left the entry at ``sys.path[0]`` for the life of
    the process is what made one planted fake ``hermes_cli`` poison a whole
    pytest run; see docs/audits/orch-waker-import-leak_t_2be3b04e.md §6).
    Everything Hermes-side that can trigger an import — both imports below —
    stays inside the window; the returned module object needs no path to stay
    usable, because a loaded package resolves its submodules through its own
    ``__path__``.

    On any failure it returns None WITHOUT raising; the caller
    (``_has_active_work``) then fails safe to True (never treat an
    unevaluable interlock as idle). The failure is recorded + logged once via
    ``_note_kanban_unavailable`` so ``status`` surfaces it.
    """
    hermes_path = os.path.expanduser(
        os.environ.get("HERMES_AGENT_PATH", _HERMES_AGENT_PATH))
    if not os.path.isdir(hermes_path):
        _note_kanban_unavailable(
            f"Hermes agent source not found at {hermes_path!r} — cannot import "
            f"hermes_cli.kanban_db. Set HERMES_AGENT_PATH if it lives elsewhere.",
            quiet=quiet)
        return None
    try:
        with hermes_import.agent_tree_on_path(hermes_path):
            from hermes_cli import kanban_db  # noqa: PLC0415
            # ``connect``/``connect_closing`` moved to ``hermes_cli.kanban_db_connect``;
            # ``kanban_db.connect`` is a removal-scheduled compat shim that emits
            # HermesPluginCompatWarning. Bind the canonical callables from the new
            # module onto ``kanban_db`` so ``.connect`` / ``.connect_closing`` resolve
            # from __dict__ (never the shim). Do NOT make this a hard gate: a Hermes
            # with only the pre-move path still works (its ``kanban_db.connect`` is a
            # native compat shim there — no warning) — only bind what the new module
            # provides, silently falling back otherwise.
            try:
                from hermes_cli import kanban_db_connect  # noqa: PLC0415
            except Exception:
                kanban_db_connect = None
    except Exception as e:
        _note_kanban_unavailable(
            f"could not import hermes_cli.kanban_db from {hermes_path!r}: {e}",
            quiet=quiet)
        return None
    if kanban_db_connect is not None:
        for _n in ("connect", "connect_closing"):
            if hasattr(kanban_db_connect, _n):
                setattr(kanban_db, _n, getattr(kanban_db_connect, _n))
    _KANBAN_LOAD["ok"] = True
    _KANBAN_LOAD["reason"] = ""
    return kanban_db


# ── keeping a BORROWED read silent ─────────────────────────────────────────
# :func:`_load_kanban_db_or_default` is the repo's ONE "import Hermes' kanban
# lib" seam, and when the library is unreachable it reports itself through
# :func:`_note_kanban_unavailable` / :func:`_note_prci_unavailable` — both of
# which write one WARN through ``daemon_ops.log``, i.e. a file under
# ``$HSCC_HOME`` (``daemon_ops.py:597`` -> ``append_rotating`` :575, ``LOG_FILE``
# :19; the write is unconditional, only the stderr echo is conditional). For the
# daemon that is right: the interlock is its own business, and it budgets one
# line per process. A *documented read* that borrows the seam inherits the write
# anyway, and that is not right — ``hscc autodown status``'s own docstring says
# "Never writes, never creates, never acts" (``autodown_cli.py:223-229``) and
# ``hscc kanban --help`` sells ``blocked`` / ``stale`` / ``monitor`` as list
# verbs. All five of those doors create ``$HSCC_HOME/daemon.log`` today, each
# emitting the SAME WARN line — the signature of one borrowed leaf
# (docs/audits/read-surface-logging_t_88abe739.md §2).
#
# So the fix sits at the BORROWER, never at the leaf: a read that has to stay
# silent borrows this module's logger for the duration of ONE call and hands it
# back. The daemon's own write-side callers are not wrapped and are not
# silenced. Shape proven by PR #716 for the ``orch_wake_subs`` doctor row
# (``hscc-bootstrap/doctor_orch_subs.py::_silent_read``); this is that shape
# living next to the seam so every borrower can use it.


def _silent(*_args, **_kwargs) -> None:
    """A logger that writes nothing. Stands in for the kanban leaf's logger."""


def _kanban_warn(msg):
    """The kanban interlock's one WARN route — the ONLY call :func:`silent_read` mutes.

    Deliberately an indirection rather than a bare ``log(...)`` at the call site:
    the leaf a borrowed read must not speak through is THIS one, and only this
    one. The sibling ``_note_prci_unavailable`` keeps calling ``log`` directly,
    on purpose — ``test_autodown_cli.py::TestStatus::test_status_json_survives_a_real_gh_blip``
    pins that a PR/CI screen which could not be evaluated stays visible on stderr
    and in the log file from this very door ("Silence here would mean the
    fail-safe went quiet", t_18318fd9). Muting the whole module ``log`` name
    would have quietly overridden that decision; the audit's five doors all emit
    the KANBAN line, so muting the kanban leaf closes the measured class and
    leaves the other verdict intact.
    """
    log(msg, "WARN")


@contextmanager
def silent_read():
    """Borrow the kanban leaf's logger for the duration of one read, then give it back.

    Inside the ``with`` block, :func:`_kanban_warn` is a no-op, so the WARN that
    ``_note_kanban_unavailable`` would have appended to
    ``$HSCC_HOME/daemon.log`` is not written. Used by the documented-read doors
    (``autodown_cli._cmd_status``, ``kanban_blocked.list_blocked_tasks`` /
    ``recover_blocked_task``, ``kanban_cli._cmd_stale``,
    ``kanban_live.collect``); never by the daemon's loops, which keep their
    logging untouched. The PR/CI WARN is NOT muted — see :func:`_kanban_warn`.

    Restoring the WARN budget is the half that keeps this honest.
    ``_note_kanban_unavailable`` sets ``warned = True`` *before* it logs, so a
    caller that muted only the logger would also silently spend the process's
    single WARN: a long-lived process that imports a read door once would then
    never tell its operator about a genuine interlock failure — a fail-open
    dressed up as a fix. So the budget is captured and restored in ``finally``
    alongside the logger (and ``_PRCI_LOAD``'s too, defensively, so widening
    this window later can never spend an alarm it does not own). The read is
    allowed to be quiet; it is not allowed to spend somebody else's alarm.

    Nothing becomes invisible. Only the FILE write is muted:
    ``_note_kanban_unavailable`` records ``ok``/``reason`` in ``_KANBAN_LOAD``
    BEFORE it logs, so ``hscc autodown status`` still names why the interlock is
    unevaluable (its ``kanban_ok``/``kanban_reason`` payload fields and the human
    panel's ``kanban interlock: UNEVALUABLE — …`` row), the doctor row still
    reports UNCHECKED, and ``hscc kanban stale`` / ``monitor`` still print the
    reason in their own ``errors`` payload (``autodown.py:658``,
    ``kanban_live.py:384``).

    Scoped to the ONE call: the swap is undone in ``finally``, so every other
    consumer's logging is untouched the moment the read returns. It mutates a
    module global, so a process with concurrent logging threads would see the
    window (the CLI doors this guards are one-shot processes; a server that
    wants the same quiet should scope the same way, per call).
    """
    global _kanban_warn
    real_warn = _kanban_warn
    budgets = (
        (_KANBAN_LOAD, _KANBAN_LOAD.get("warned")),
        (_PRCI_LOAD, _PRCI_LOAD.get("warned")),
    )
    _kanban_warn = _silent
    try:
        yield
    finally:
        _kanban_warn = real_warn
        for load, budget in budgets:
            if budget is not None:
                load["warned"] = budget


def kanban_check_state():
    """Report the kanban interlock resolution for ``hscc autodown status``.

    Returns None when the daemon has not yet evaluated it, otherwise a dict
    ``{ok: bool, reason: str}`` describing the last resolution. This lets an
    operator see — from ``status`` — that the kanban interlock is unevaluable
    and why, instead of guessing why autodown never fires.
    """
    if _KANBAN_LOAD.get("ok") is None:
        return None
    return {"ok": _KANBAN_LOAD["ok"], "reason": _KANBAN_LOAD["reason"]}



def classify(idle_state_block, autodown_state):
    """Classify the serving layer from the watchdog block + autodown state.

    The unit classification decision table of design §5. Pure function: given
    the watchdog block dict (from lifecycle.load_watchdog_block) and the
    autodown config dict (from load_config), classify the (non-keepalive)
    serving layer as one of:

    ``expected_down``
        The layer is intentionally down by autodown: the watchdog block is set
        with ``intentional == "autodown"`` and autodown state is ``"down"``.
        The watchdog must NOT resurrect it.
    ``waking``
        The block is latched with ``intentional == "autodown"`` and autodown
        state is ``"waking"`` — a normal, expected transition: the wake is
        bringing the serving layer up, so the streams are legitimately not
        healthy yet (models still loading). NOT a fault, but distinct from
        ``expected_down``: the layer is coming back, not off by design.
    ``should_be_up``
        The block is latched with ``intentional == "autodown"`` but the layer
        is neither confirmed down nor waking (state is ``up``/``error``/missing)
        — an in-progress or failed transition. The layer should be up: finish
        the wake (or resume supervision). Never leave it parked.
    ``healthy``
        No intentional autodown block — the watchdog supervises normally. A
        wake-failure ``state: "error"`` lands here once its block is cleared:
        the watchdog supervises and can heal whatever is actually there.

    Later phases extend this per-unit (which specific units are in the
    teardown set); Phase 1 provides the layer-level decision table the
    intentional-aware watchdog fork consults.
    """
    autodown_state = autodown_state or {}
    idle_state_block = idle_state_block or {}

    blocked = bool(idle_state_block.get("blocked"))
    intentional = idle_state_block.get("intentional")
    ad_state = autodown_state.get("state", "up")

    if blocked and intentional == "autodown" and ad_state == "down":
        return "expected_down"
    if blocked and intentional == "autodown" and ad_state == "waking":
        # Normal, expected transition — wake in progress, streams not healthy
        # yet. Distinct from should_be_up so verify can say "coming up" rather
        # than falsely flag the layer while it is genuinely still loading.
        return "waking"
    if blocked and intentional == "autodown":
        # Block latched but layer not confirmed down nor waking (up/error/missing).
        return "should_be_up"
    return "healthy"


def intentional_window(verdict):
    """True when an intentional-autodown window is active.

    The single breadth-of-window predicate built on ``classify()``: True for
    both ``expected_down`` (serving layer off by design) and ``waking`` (coming
    up, not yet healthy) — in both the layer is not expected to be healthy, so
    an unhealthy/unserving report is a legitimate non-fault. False for
    ``should_be_up`` and ``healthy`` — there the layer should be healthy, so an
    unhealthy report is a real fault.

    Every caller that must know "is this unhealthy because of a deliberate
    autodown transition" (the verify reader and the stream writers in
    ``health.py``) consults this SAME predicate on the SAME ``classify()`` table
    rather than re-deriving the rule, so writer and reader always agree.
    """
    return verdict in ("expected_down", "waking")


# ---------------------------------------------------------------------------
# Phase 3 — cycle() idle evaluation + safety interlocks (§1, §6)
# ---------------------------------------------------------------------------

# Default path to the fleet agents.json (health.py:551). Overridable in tests
# so cycle() never reads the real ~/.hscc.
AGENTS_FILE = os.path.expanduser("~/.hscc/agents.json")


def _parse_iso(ts):
    """Parse an ISO 8601 timestamp into an aware datetime, or None on failure.

    Fail-safe helper for the elapsed-window measure (§1c): a value we cannot
    parse is NOT idle. ``fromisoformat`` accepts the ``+00:00`` / ``Z`` / offset
    forms produced by ``now_iso()``.
    """
    try:
        return datetime.datetime.fromisoformat(ts)
    except (ValueError, TypeError, AttributeError):
        return None


def _window_elapsed(cfg, now=None):
    """True when ``now - last_activity_iso >= idle_minutes`` (§1c/§6.3).

    Fail-safe in both ambiguous directions:
    - A NULL/absent ``last_activity_iso`` does NOT count as \"infinitely idle\"
      (§1e warm-up/first-boot guard). We treat it as \"activity just now\" — stamp
      it with ``now`` and return False — so a fresh install can never
      immediately tear down.
    - An unparseable timestamp ⇒ not idle (never tear down on a signal we
      cannot verify).
    - ``idle_minutes <= 0`` (§7: \"0 = only via explicit wake/never auto\") ⇒
      never auto-teardown.
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    idle_minutes = cfg.get("idle_minutes") or 0
    last = cfg.get("last_activity_iso")
    if not last:
        # Warm-up guard: NULL/absent ⇒ activity \"just now\". Stamp it.
        cfg["last_activity_iso"] = now.isoformat()
        try:
            save_config(cfg)
        except Exception:
            pass  # stamping best-effort; fail-safe regardless
        return False
    if idle_minutes <= 0:
        return False
    last_dt = _parse_iso(last)
    if last_dt is None:
        # Unparseable timestamp ⇒ NOT idle.
        return False
    elapsed_min = (now - last_dt).total_seconds() / 60.0
    return elapsed_min >= idle_minutes


def _agents_idle(agents_file=None):
    """True when EVERY enabled agent in agents.json is ``idle`` (§1b/§6.2).

    Idle requires no enabled agent to be mid-turn (working) or failed — the
    same status vocabulary ``health.check_heartbeat`` tallies (health.py:561,
    statuses ``idle``/``working``/``failed``). Disabled agents are not running,
    so they cannot be mid-work and do not gate idle.

    Fail-safe (mirrors §1a): an unreadable / missing / corrupt agents.json, or
    an unexpected shape, means we cannot positively verify all agents are idle
    ⇒ False (NOT idle, never tear down).
    """
    path = agents_file or AGENTS_FILE
    try:
        with open(path) as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return False
    if not isinstance(data, dict):
        return False
    agents = data.get("agents", [])
    if not isinstance(agents, list):
        return False
    for a in agents:
        if not isinstance(a, dict):
            continue
        if not a.get("enabled", True):
            continue  # disabled agent never gates idle
        if a.get("status") != "idle":
            # working / failed / anything-else ⇒ NOT idle.
            return False
    return True


def _default_keepalive_ok(pauses_directory=None):
    """True iff every present keepalive unit's HEAD node answers healthy (§1f/§6.4).

    A keepalive unit may span multiple nodes (tensor-parallel across two GPUs);
    only the HEAD node (the span primary) serves an HTTP API — TP peers expose
    no endpoint of their own and must NOT be probed individually. So we probe
    the head (first node) of each unit, not every node, reusing how
    ``health.check_workers`` (health.py:1002) already judges the same units:
    it computes ``_tp_peer_nodes`` (health.py:407, via cmdlib's
    ``serving_unit_scoreboard`` — the single source of truth) and treats any
    NON-primary span member as healthy without a standalone probe. A node that
    is a TP peer this run is skipped; every remaining (head) node must answer
    ``/health``.

    Keepalive units are NO LONGER exempt from teardown (C4 reversed) — fleet
    down takes the whole serving layer incl. keepalive units. The ``keepalive_ok``
    INTERLOCK is still a separate "don't shut down mid-problem" gate: if a
    keepalive unit is itself unhealthy we abort, so we do not tear the whole
    fleet down while a worker is mid-flight relying on it (§6.4). Fail-safe:
    any inability to load serving, resolve the unit set, resolve tp-peers, or
    probe a unit's head ⇒ False (abort teardown) AND log why — we never tear
    down on an unverifiable keepalive signal. With no keepalive units present,
    there is nothing to protect ⇒ True.

    A PARKED unit is not an unhealthy one (t_eec97ea8, reading (b))
    ---------------------------------------------------------------
    A keepalive unit whose span the node-pause overlay holds is EXEMPT from this
    gate — it contributes no ``False``. §6.4's rationale is "do not tear the
    fleet down MID-PROBLEM while a WORKER IS MID-FLIGHT relying on it"; neither
    half of that premise holds for a park. The operator stopped the unit, so
    nothing is relying on it, and its absence is a stated intention rather than
    a fault — the same affirmative-operator-statement argument the watchdog
    seam runs ("no strike, no page", #565) and the wake seam runs
    (``_partition_wake_plan``, t_af9901e2). Without the exemption the overlay
    would be honoured by every start path in the daemon and would still, alone,
    disable the fleet's only automatic power-down for the whole duration of a
    park — a training run on one GPU silently keeps the entire fleet powered.

    Three things this does NOT relax:
      * every UNVERIFIABLE signal still fails closed — unparseable serving, an
        unresolvable unit set, failed tp-peer resolution, or an unhealthy or
        raising probe on a unit that is NOT parked all ⇒ False, exactly as
        before the seam existed;
      * an unreadable overlay exempts NOTHING (``_parked_nodes`` returns the
        empty set on a failed read), so a broken overlay leaves the pre-seam
        conservative behaviour standing — the opposite polarity to the wake
        seam's fail-open, which is deliberate: for a start, failing open risks
        one bad start; for an interlock, failing open would permit a teardown on
        an unverified signal;
      * the exemption is per unit and keyed on the unit's FULL SPAN
        (``nodes`` ∩ the overlay, never the single ``node`` key) for the reason
        ``node_pauses``' "WHAT A SKIP SEAM MUST ASK" gives: a TP span with one
        parked member is down as a whole, so probing its head would abort
        teardown forever — which is the very bug this seam closes.

    ``pauses_directory`` is the overlay's explicit-root seam, threaded in from
    ``cycle()`` / ``teardown()``; ``None`` resolves HOME's ``~/.hscc``, the
    record the CLI writes.
    """
    try:
        from . import serving
        from .util import http_check
        from .health import _tp_peer_nodes
    except Exception as e:
        log(f"Autodown keepalive check unavailable: {e}", "WARN")
        return False
    try:
        units = serving.keepalive_units(serving.load_serving())
    except Exception as e:
        log(f"Autodown keepalive: cannot resolve unit set: {e} — aborting "
            f"teardown", "WARN")
        return False
    if not units:
        return True  # no keepalive units to be unhealthy
    # Read the overlay ONCE for the whole pass: two reads could disagree across
    # a pause the CLI wrote in between, and an interlock built from two
    # different overlays is worse than one built from a stale one.
    parked = _parked_nodes(pauses_directory, context=KEEPALIVE_INTERLOCK_CONTEXT)
    exempted = []
    try:
        # Non-primary members of multi-node/tp spans serve through their head
        # and expose no endpoint of their own — reusing check_workers' exact
        # health judgment for the same units.
        tp_peers = _tp_peer_nodes()
    except Exception as e:
        log(f"Autodown keepalive: tp-peer resolution failed: {e} — aborting "
            f"teardown", "WARN")
        return False
    for u in units:
        node = u["node"]
        span = [n for n in (u.get("nodes") or []) if n] or [node]
        if parked and set(span) & parked:
            # Parked by the operator ⇒ not unhealthy (see the note above). The
            # whole span goes, so this holds whether the entry is the head or a
            # TP peer, and the probe below is never issued for it.
            exempted.append(u.get("id") or f"{node}:{u['port']}")
            continue
        if node in tp_peers:
            # TP peer serves through the unit's head — no standalone endpoint,
            # so it cannot independently be down. Do not probe it.
            continue
        try:
            url = f"http://{node}:{u['port']}/health"
            if not http_check(url, timeout=5).get("ok"):
                log(f"Autodown keepalive: unit {u['id']} head "
                    f"{node}:{u['port']} unhealthy — aborting teardown", "WARN")
                return False
        except Exception as e:
            log(f"Autodown keepalive: probe of {u['id']} "
                f"({node}:{u['port']}) failed: {e} — aborting teardown", "WARN")
            return False
    if exempted:
        # INFO, not WARN: a park lasts hours or days and this runs every tick,
        # so a per-tick WARN would train the operator to ignore WARNs. The file
        # write is unconditional, so the exemption is never invisible.
        log(f"Autodown keepalive: {len(set(exempted))} keepalive unit(s) parked "
            f"by the pause overlay — not counted unhealthy: "
            f"{', '.join(sorted(set(exempted)))}", "INFO")
    return True


# ---------------------------------------------------------------------------
# PR/CI idle interlock (§1a extension) — never tear down while PRs or CI run
# ---------------------------------------------------------------------------
# The kanban idle predicate only sees task states; it is BLIND to a live
# review/merge cycle or a running CI build. Powering the fleet down mid-PR
# (destroying/half-applying that work) or mid-CI (killing the build) is exactly
# the kind of destructive surprise autodown must avoid. So open PRs and active
# CI runs on the tracked repos count as ACTIVE work, exactly like a running
# kanban card — they preset idle (§1d activity source) AND hard-block teardown
# (§1a/§6 interlock).
#
# Fail-safe direction is identical to the kanban interlock: an unreachable /
# unevaluable PR/CI source ⇒ ACTIVE ⇒ never tear down on an unverifiable
# signal. The interlock returns True (active) on any screen failure or unknown
# state; it returns False (idle w.r.t. PR/CI) ONLY when every tracked repo is
# POSITIVELY clear of both open PRs and running CI.

# Sentinel returned by the PR/CI screen when the source cannot be reached.
_PRCI_UNREACHABLE = "<prci-unreachable>"

# The default set of "tracked repos" the real PR/CI screen probes. These are
# the repos whose open PRs / running CI represent live fleet work (the hscc
# project's primary codebases). Overridable via env (matching the project's
# knob convention) so an operator can scope or empty the set; empty ⇒ nothing
# is probed ⇒ the screen reports clear. Repo identifiers are "<owner>/<name>"
# so `gh` queries them without resolving remotes.
DEFAULT_PRCI_REPOS = tuple(
    r for r in os.environ.get(
        "HSCC_AUTODOWN_PRCI_REPOS",
        "pom11/hscc,pom11/ecofire,pom11/flightdeck,pom11/efsdriver",
    ).split(",") if r.strip()
)

# Module-level TTL cache for the REAL gh screen so the 30s cycle never hammers
# the GitHub API on every tick. Cacheable only off the real subprocess path —
# an injected checker (always used in tests) bypasses it entirely, so tests
# never observe caching. Default 90s ≈ 3 daemon ticks.
PRCI_CACHE_TTL = guard_env.read_float("HSCC_AUTODOWN_PRCI_TTL", 90.0)
_prci_cache = {"at": 0.0, "key": None, "result": None}


def _screen_prci(repos=None, run=None, _now=None):
    """Screen the tracked repos for open PRs or running CI via ``gh``.

    Returns ``_PRCI_UNREACHABLE`` when the source cannot be reached
    (fail-safe: never act on an unverifiable signal), otherwise a dict
    ``{open_prs, active_runs, repos}`` counting open PRs and in-progress /
    queued CI runs across the repo set.

    For each repo we run ``gh pr list --state open`` (count) and probe both
    ``gh run list --status in_progress`` and ``--status queued`` (count; ``gh
    run list`` takes a single status at a time). ``--limit`` keeps PRs cheap;
    ``run list`` needs a generous limit so an active run at the tail is not
    missed. Anything that prevents a confident answer — missing/raising
    ``gh``, a nonzero exit, unreadable output, a timeout — is a screen failure
    ⇒ ``_PRCI_UNREACHABLE``, because we must never report "clear" on a signal
    we could not verify. One repo failing poisons the whole screen (never tear
    down on a partially-verifiable fleet).

    ``run`` is an injectable ``subprocess.run``-like runner (tests never touch
    the real network); ``_now`` an injectable clock for the TTL cache. With no
    ``repos`` it probes ``DEFAULT_PRCI_REPOS``.
    """
    if run is None:
        run = subprocess.run
    repos = list(repos) if repos else list(DEFAULT_PRCI_REPOS)
    if not repos:
        # Nothing tracked ⇒ positively nothing to screen ⇒ clear.
        return {"open_prs": 0, "active_runs": 0, "repos": []}
    key = tuple(repos)
    now = _now() if _now else time.monotonic()
    if (_prci_cache["key"] == key
            and now - _prci_cache["at"] < PRCI_CACHE_TTL):
        return _prci_cache["result"]  # fresh cache hit off the real path
    result = _screen_prci_uncached(repos, run)
    _prci_cache["at"] = now
    _prci_cache["key"] = key
    _prci_cache["result"] = result
    return result


def _screen_prci_uncached(repos, run):
    """The real per-repo ``gh`` probes, uncached. See ``_screen_prci``."""
    total = {"open_prs": 0, "active_runs": 0, "repos": []}
    for repo in repos:
        try:
            open_prs = _gh_count(run, repo, "pr list", "--state open")
            # ``gh run list`` accepts ONE status value at a time (−s takes a
            # single value, NOT a comma list), so probe the two "active"
            # statuses separately and sum.
            in_progress = _gh_count(
                run, repo, "run list", "--status in_progress")
            queued = _gh_count(run, repo, "run list", "--status queued")
            active_runs = in_progress + queued
        except Exception:
            return _PRCI_UNREACHABLE  # any repo unreachable ⇒ fail-safe
        total["open_prs"] += open_prs
        total["active_runs"] += active_runs
    total["repos"] = list(repos)
    return total


def _gh_count(run, repo, verb, arg):
    """Run one ``gh <verb> --repo <repo> <arg>`` count probe, or raise.

    Raises on ANY screen failure (nonzero exit, timeout, missing gh, unparsed
    output) so the caller's single ``except`` fails safe. ``--limit 1`` for
    ``pr list`` keeps it cheap; ``run list`` uses ``--limit 50`` so an active
    run buried past the default window is still caught. The raw JSON is parsed
    and its ``length`` returned as the count.
    """
    limit = 50 if "run list" in verb else 1  # pr list needs only 1; run list 50
    # ``verb`` (e.g. ``"pr list"``) and ``arg`` (e.g. ``"--state open"``) each
    # arrive as single strings containing spaces — split both into separate
    # argv tokens, since ``subprocess`` passes a list element verbatim (a
    # literal ``"pr list"`` would be an unknown command). ``--json``/``-q``
    # count the list length off the raw JSON.
    proc = run(
        ["gh"] + verb.split() + ["--repo", repo] + arg.split()
        + ["--limit", str(limit),
           "--json", "number" if "run list" not in verb else "databaseId",
           "-q", "length"],
        capture_output=True, text=True, timeout=15,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gh {verb} {repo} rc={proc.returncode}: "
                           f"{proc.stderr.strip()}")
    try:
        return int(proc.stdout.strip())
    except (TypeError, ValueError):
        raise RuntimeError(f"gh {verb} {repo} unparsed output: "
                           f"{proc.stdout.strip()!r}")


def _prci_screen_active(result):
    """Normalize a PR/CI screen result to a bool: has ANY open PR / active run.

    Accepts either the ``_PRCI_UNREACHABLE`` sentinel or a dict from
    ``_screen_prci``. Never raises. ``_PRCI_UNREACHABLE`` ⇒ True (fail-safe).
    Any positive count ⇒ True. A recognized dict with both counts zero ⇒ False.
    Any other / ambiguous shape ⇒ True (fail-safe: never call an unclear
    screen "clear").
    """
    if result is _PRCI_UNREACHABLE:
        return True  # unverifiable signal ⇒ treat as active
    if isinstance(result, dict):
        open_prs = result.get("open_prs")
        active_runs = result.get("active_runs")
        if isinstance(open_prs, int) and isinstance(active_runs, int):
            return open_prs > 0 or active_runs > 0
    return True  # ambiguous / unreadable shape ⇒ fail-safe active


def _has_active_pr_ci(prci_checker=None):
    """True if a tracked repo has an open PR or running CI (§1a interlock).

    True ⇒ ACTIVE ⇒ NOT idle ⇒ never tear down. False only when the PR/CI
    screen is POSITIVELY clear. Fail-safe: an unreachable / raising checker,
    the ``_PRCI_UNREACHABLE`` sentinel, or any ambiguous screen ⇒ True.

    ``prci_checker`` is an injectable zero-arg callable returning
    ``_PRCI_UNREACHABLE`` or a screen dict (from ``_screen_prci``). Tests pass
    a fake so they never hit a real repo/remote/network; when omitted the real
    ``gh`` screen (with its TTL cache) is used.
    """
    if prci_checker is None:
        prci_checker = _screen_prci
    try:
        result = prci_checker()
    except Exception as e:
        # A raising checker ⇒ cannot verify ⇒ fail safe active + surface it.
        # Record the sentinel as the blocking signal here too: this is the same
        # "could not evaluate the source" case as a returned sentinel, and
        # without it ``blocking`` keeps whatever a PREVIOUS call left in it
        # (often None ⇒ the CLI prints "open PR / active CI run", naming work
        # that does not exist, or "PR/CI" from a stale earlier screen).
        _note_prci_unavailable(f"PR/CI checker raised: {e}")
        _note_prci_blocking(_PRCI_UNREACHABLE)
        return True
    if _prci_screen_active(result):
        # Note WHY (PR vs CI vs unreachable) for ``hscc autodown status``.
        if result is _PRCI_UNREACHABLE:
            # Unreachable is NOT "active work": record the sentinel as the
            # blocking signal and DO NOT fall through to _note_prci_active().
            # _note_prci_active() sets ok=True/reason="" and blocking="PR/CI",
            # which clobbered the ok=False/reason the WARN just recorded, so
            # ``autodown status`` told the operator "PR/CI check OK — blocked
            # by open PR / active CI run" when the source was in fact never
            # reached. It also made the CLI's sentinel branch
            # (autodown_cli._cmd_status, ``prci == _PRCI_UNREACHABLE``) dead
            # code, since ``blocking`` could only ever be "PR/CI" or None.
            # This matches the contract documented on prci_blocking_signal().
            _note_prci_unavailable("PR/CI source unreachable — treating as "
                                   "active (fail-safe)")
            _note_prci_blocking(_PRCI_UNREACHABLE)
            return True
        _note_prci_active()
        return True
    _note_prci_clear()
    return False


def _note_prci_clear():
    """Record a positively-clear PR/CI screen and reset the stale failure state.

    Mirrors ``_note_prci_active``. Resetting ``ok``/``reason``/``warned``
    matters: without it, a screen that went unreachable and later recovered
    would keep reporting ``ok=False`` with the old reason (the previous
    ``_note_prci_blocking(None)`` only cleared ``blocking``), so status would
    claim an unevaluable interlock long after the gh blip had cleared.
    """
    _PRCI_LOAD["blocking"] = None
    _PRCI_LOAD["ok"] = True
    _PRCI_LOAD["reason"] = ""
    _PRCI_LOAD["warned"] = False


# In-memory bookkeeping so ``hscc autodown status`` can name WHY PR/CI keeps
# the interlock active (mirrors the kanban interlock's ``_KANBAN_WORK`` /
# ``_KANBAN_LOAD`` pattern). ``blocking`` is None when clear, otherwise
# "PR/CI"; ``ok``+``reason`` describe the last PR/CI source resolution for the
# unverifiable/unevaluable case.
_PRCI_LOAD = {"blocking": None, "ok": None, "reason": "", "warned": False}


def _note_prci_active():
    _PRCI_LOAD["blocking"] = "PR/CI"
    _PRCI_LOAD["ok"] = True
    _PRCI_LOAD["reason"] = ""
    _PRCI_LOAD["warned"] = False


def _note_prci_blocking(blocking):
    _PRCI_LOAD["blocking"] = blocking


def _note_prci_unavailable(reason):
    """Record that the PR/CI interlock is unevaluable and log it ONCE.

    Updates the module-level ``_PRCI_LOAD`` so ``hscc autodown status`` can
    show the truth, and emits a single WARN log line (not one per daemon tick)
    via ``daemon_ops.log``. Does not raise — the caller still fails safe (the
    interlock stays active).
    """
    _PRCI_LOAD["ok"] = False
    _PRCI_LOAD["reason"] = reason
    if not _PRCI_LOAD["warned"]:
        _PRCI_LOAD["warned"] = True
        try:
            log(f"Autodown PR/CI interlock unevaluable: {reason}", "WARN")
        except Exception:
            pass  # logging must never break the fail-safe


def prci_blocking_signal():
    """Return what (if anything) the PR/CI interlock blocks on.

    Read by ``hscc autodown status``: ``None`` when PR/CI is clear, ``"PR/CI"``
    when an open PR / active run is keeping the interlock active, and the
    ``_PRCI_UNREACHABLE`` sentinel when we could not evaluate the source. Only
    populated in the process that ran ``_has_active_pr_ci``.
    """
    return _PRCI_LOAD["blocking"]


def prci_check_state():
    """Report the PR/CI source resolution for ``hscc autodown status``.

    Returns None when the daemon has not yet evaluated it, otherwise a dict
    ``{ok: bool, reason: str, blocking: str|None}`` describing the last
    resolution: ``ok`` True with ``blocking`` "PR/CI" when an open PR / active
    run is holding the interlock; ``ok`` False with a ``reason`` when the
    source is unreachable (fail-safe active); ``ok`` True with ``blocking``
    None when PR/CI is positively clear.
    """
    return {"ok": _PRCI_LOAD["ok"], "reason": _PRCI_LOAD["reason"],
            "blocking": _PRCI_LOAD["blocking"]}


# ── cross-process interlock snapshot (GAP-F-6, audit F) ────────────────────
# ``kanban_check_state()`` and ``prci_check_state()`` above are the truth, but
# they are MODULE STATE in the process that evaluated them — the daemon. That
# is exactly why ``hscc verify`` / ``hscc doctor`` could never see an
# unevaluable interlock: a fresh CLI process has ``_PRCI_LOAD["ok"] is None``
# and ``_KANBAN_LOAD["ok"] is None``, so the #135 sentinel (PR/CI unreachable,
# fail-safe toward "never tear down") was visible ONLY inside
# ``hscc autodown status``, which re-evaluates the screens itself. A cluster
# that never scales down because gh auth expired — or because one board went
# unreadable — cost money in silence.
#
# So the daemon persists what it last knew. ONE writer (the autodown tick,
# daemon_ops._autodown_tick — a finally-block call, so it fires on every path
# including the disabled short-circuit and a raising cycle), ONE reader
# (``read_interlock_snapshot`` → verify's ``autodown_interlock`` row). The
# file is a snapshot of the LAST evaluation, stamped with the writing pid and
# wall clock, so a reader can tell "the daemon says it is unevaluable" from
# "nobody has ever evaluated it" and from "this is stale — the daemon stopped
# ticking". Those three must never share a rendering.
INTERLOCK_STATE_FILE = os.path.expanduser("~/.hscc/autodown_interlock.json")

#: How old the snapshot may be before a reader must stop trusting it. The tick
#: cadence is 30 s (daemon_ops.run_autodown_loop), so this is ~20 missed ticks
#: — room for a slow tick or a restart, tight enough that a dead autodown
#: thread stops passing as healthy within minutes.
INTERLOCK_SNAPSHOT_MAX_AGE_S = 600


def _interlock_state_path():
    """The snapshot path, resolved at CALL time via expanduser.

    Resolving per call (not once at import) is what lets the suite's
    ``_isolate_hscc`` expanduser redirect move every test onto a tmp path, so
    no test can read or write the operator's real ``~/.hscc``. Same convention
    as ``dispatcher_wedge._recover_state_path``.
    """
    return os.path.expanduser("~/.hscc/autodown_interlock.json")


def interlock_snapshot_payload(cfg=None, now=None):
    """Build the snapshot document from this process's last interlock knowledge.

    Pure read of the module state the interlocks already maintain — it does NOT
    re-evaluate anything, so building it costs no board read and no ``gh``
    call. ``cfg`` is the tick's already-loaded config (never re-read here: the
    caller owns the config read). Returns the dict ``write_interlock_snapshot``
    persists.
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    kc = kanban_check_state()
    pci = prci_check_state()
    return {
        "pid": os.getpid(),
        "at": now if now is not None else time.time(),
        "enabled": bool(cfg.get("enabled")),
        "state": cfg.get("state"),
        # None = this process has never resolved the signal (distinct from
        # True/False). A reader must not collapse it into either.
        "kanban_ok": kc["ok"] if kc else None,
        "kanban_reason": (kc or {}).get("reason", ""),
        "kanban_blocking": kanban_blocking_board(),
        "prci_ok": (pci or {}).get("ok"),
        "prci_reason": (pci or {}).get("reason", ""),
        "prci_blocking": (pci or {}).get("blocking"),
        # The sentinel spelled out, so a reader never has to import the
        # private constant to recognise the unevaluable case.
        "prci_unreachable_sentinel": _PRCI_UNREACHABLE,
    }


def write_interlock_snapshot(cfg=None, state_file=None, now=None):
    """Persist the interlock snapshot. Best-effort: never raises.

    Atomic (tmp + ``os.replace``) so a reader never sees a half-written
    document. An unwritable path (read-only fs, missing dir) is swallowed —
    this runs in the daemon's autodown thread, where a diagnostics write must
    never break the tick that owns teardown safety.
    """
    path = state_file or _interlock_state_path()
    payload = interlock_snapshot_payload(cfg=cfg, now=now)
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            json.dump(payload, f, indent=2, default=str)
        os.replace(tmp, path)
    except OSError:
        pass
    return payload


def read_interlock_snapshot(state_file=None):
    """The persisted interlock snapshot, or None. Never raises.

    None means "no snapshot exists" — distinct from a snapshot whose fields
    are None, which means "evaluated as unresolved". A non-dict / corrupt
    document is also None: an unreadable snapshot must not be reported as an
    interlock verdict (honest-signal rule — an environment fault is never
    rendered as a data fact; the reader renders it as unverifiable).
    """
    path = state_file or _interlock_state_path()
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _is_idle(cfg, kanban_db=None, agents_file=None, now=None,
             keepalive_ok=None, prci_checker=None, pauses_directory=None):
    """Evaluate the FULL idle conjunction (§1/§6) — all must hold.

    ``True`` only when every interlock positively clears. Any single false, or
    any signal we could not verify, ⇒ ``False`` (not idle, no teardown).
    Small helpers are injectable (Phase 1 ``_has_active_work(kanban_db=...)``,
    ``agents_file`` for §1b, ``now`` for the clock, ``keepalive_ok`` for §6.4,
    ``prci_checker`` for the §1a PR/CI interlock) so cycle() is unit-testable
    without the daemon or the real ~/.hscc / ~/.hermes.

    ``pauses_directory`` reaches the §6.4 interlock's own default: it is the
    overlay's explicit-root seam, read there and nowhere else in the
    conjunction. An injected ``keepalive_ok`` is the caller's whole gate and
    stays zero-argument — the seam it replaces does not get to demand one.
    """
    # 6.1 Kanban work (§1a) — _has_active_work True ⇒ active ⇒ not idle.
    if _has_active_work(kanban_db):
        return False
    # 6.1b PR/CI work (§1a extension) — open PR / running CI ⇒ active, and an
    #     unreachable PR/CI source fails safe to active (never tear down on an
    #     unverifiable signal — identical direction to the kanban interlock).
    if _has_active_pr_ci(prci_checker):
        return False
    # 6.2 Agent liveness (§1b) — every enabled agent must be idle.
    if not _agents_idle(agents_file):
        return False
    # 6.3 Elapsed window (§1c/§6.3).
    if not _window_elapsed(cfg, now):
        return False
    # 6.4 Keepalive health INTERLOCK (§1f) — keepalive units are teardown
    #     targets now (C4 reversed) but a sick one aborts: do not tear the whole
    #     fleet down mid-problem while a worker relies on it. A unit the pause
    #     overlay holds is not sick — it is parked (t_eec97ea8); see
    #     _default_keepalive_ok for why, and for what stays fail-closed.
    kh = keepalive_ok or (
        lambda: _default_keepalive_ok(pauses_directory=pauses_directory))
    try:
        if not kh():
            return False
    except Exception:
        return False  # fail-safe: unverifiable keepalive health ⇒ not idle
    return True


def _invoke_teardown():
    """Drive ``teardown()`` lazily — the Phase 4 seam.

    Phase 2 calls ``cycle`` the same way (``getattr``, missing ⇒ no-op, raising
    ⇒ caught + logged). ``teardown`` does not exist until Phase 4, so when it is
    absent cycle's idle decision simply ends the call. The full stop-order /
    watchdog-block sequence is Phase 4's job.
    """
    teardown = globals().get("teardown")
    if teardown is None:
        return  # Phase 4 not implemented yet → no teardown to run
    try:
        teardown()
    except Exception as e:
        log(f"Autodown teardown error: {e}", "ERROR")


# ---------------------------------------------------------------------------
# §8 reconcile-to-reality — state must self-describe what is actually running
# ---------------------------------------------------------------------------
# Fix 2 (SAFETY BLOCKER): even with check_workers gated, autodown must not sit
# in a "down" state while the serving layer is actually UP (something outside
# autodown started it — an operator manual `hscc cluster up`, an external
# sparkrun, a leftover wake, etc.). §8 forbids the silent half-state where a
# "down" autodown.json contradicts a serving fleet. So cycle() — when
# state == "down" — probes the layer and, if it is ACTUALLY up, reconciles to
# the truth: clears the intentional block (so the watchdog supervises what is
# running), sets state=up, and logs + notifies LOUDLY.

# Consecutive ``state == down`` cycles during which the serving layer must probe
# FULLY UP before we reconcile. Debounced so we never reconcile while a
# teardown's slow-draining stop is still in progress (verify-down is
# best-effort — health.py may briefly answer a draining container). 2 × ~30s
# cadence ≈ 60s: longer than a normal drain, short enough that a genuinely
# resurrected fleet reconciles within about a minute instead of sitting in the
# lying half-state. Configurable via env, not hardcoded (matches the project's
# knob convention).
RECONCILE_UP_DEBOUNCE = guard_env.read_int("HSCC_AUTODOWN_RECONCILE_DEBOUNCE", 2)

# In-memory consecutive-up counter for the reconcile debounce (reset on daemon
# start). Incremented while state==down AND the layer probes up; reset to 0
# whenever any unit probes down (a real teardown is still draining ⇒ keep
# waiting).
_reconcile_up_streak = 0

# Production default for the "actually up" probe; tests monkeypatch this (like
# health._autoheal_worker_fn) so a state==down cycle() test never probes the
# real cluster — the fleet's up/down is dynamic and must not leak into tests.
_reconcile_up_fn = None

# Consecutive ``state == waking`` cycles during which there is NO live lock
# holder before a stalled wake is acted upon (§8 Fix, extended to waking). A
# real wake holds the autodown O_EXCL lock for its whole duration, so a live
# holder means it is making progress. But when the wake process is KILLED the
# lock leaks with a dead holder PID and ``state`` stays ``waking`` forever —
# nothing is progressing. We debounce the no-live-holder signal before acting
# so a just-transitioning wake is never misread as stalled. 2 × ~30s cadence ≈
# 60s: short enough that a genuinely stalled wake (the reproduced wedge) is
# recovered within about a minute, not the 20+ min grace window. Configurable
# via env, matching RECONCILE_UP_DEBOUNCE's knob convention.
WAKE_STALL_DEBOUNCE = guard_env.read_int("HSCC_AUTODOWN_WAKE_STALL_DEBOUNCE", 2)

# In-memory consecutive-no-live-holder counter for the stalled-wake debounce
# (reset on daemon start). Incremented while state==waking AND no live lock
# holder; reset to 0 whenever a live holder appears (a wake is genuinely in
# flight ⇒ keep waiting).
_wake_stall_streak = 0


def _serving_actually_up(serving_path=None, http_check_fn=None):
    """True iff the serving layer is ACTUALLY up (§8 "actually up" definition).

    We define "actually up" as: the ORCHESTRATOR unit's head node answers
    healthy. Rationale:
      * The orchestrator is the fleet's serving head — the endpoint
        ``check_gateway`` / ``sparkrun status`` probe. If it answers, the fleet
        is serving, so a ``state: down`` autodown.json is unambiguously a lie.
      * The orchestrator is the ONE serving unit neither ``check_workers`` nor
        ``check_proxy`` automatically keeps alive, so its being up is a
        definitive sign an external actor (operator ``hscc cluster up``, an
        external sparkrun, a leftover wake) started it.
      * It is a single cheap head-node probe per down-cycle — exactly the
        "head-node probe per unit is already available" of the task, kept cheap
        at the 30s cadence.
    ``_build_wake_plan`` returns the orchestrator FIRST (serving.fleet_up_plan
    puts orchestrator before workers, serving.py:271), so plan[0] is the
    orchestrator. Fail-safe: unreadable serving / no orchestrator unit ⇒ False
    (do not reconcile on an unverifiable signal).
    """
    from .serving import load_serving
    serving = load_serving(serving_path)
    plan = _build_wake_plan(serving)
    if not plan or plan[0].get("kind") != "orchestrator":
        return False
    if http_check_fn is None:
        http_check_fn = _util_http_check_probe()
    try:
        res = http_check_fn(
            f"http://{plan[0]['nodes'][0]}:{plan[0]['port']}/health", timeout=5)
        return bool(res.get("ok"))
    except Exception:
        # Unreachable / probe error ⇒ NOT confidently up ⇒ don't reconcile.
        return False


def _status_interlock_context():
    """The read-only "why" context for a status payload.

    Aggregates every classifier ``hscc autodown status`` shows (blocked_by,
    kanban interlock, PR/CI interlock, active-cron split). This used to live in
    ``autodown_cli._cmd_status``; it moved here so the API's
    /v1/autodown/status imports the same function instead of copying it
    (t_8743f98c).
    """
    blocking = None
    if _has_active_work():
        blocking_board = kanban_blocking_board()
        if blocking_board and blocking_board != _UNREADABLE_BOARD:
            tasks = list_stale_tasks(
                board=blocking_board, older_than=None)["tasks"]
            if tasks:
                names = ", ".join(
                    f"{t['id']} ({t['title']})" for t in tasks[:3])
                if len(tasks) > 3:
                    names += f", … and {len(tasks) - 3} more"
                blocking = f"kanban work on board '{blocking_board}': {names}"
            else:
                blocking = f"kanban work on board '{blocking_board}'"
        else:
            blocking = "kanban work (board unknown)"
    kc = kanban_check_state()
    active_crons = list_active_cron_jobs()
    if isinstance(active_crons, list):
        cpu_only_crons = [j for j in active_crons if j.get("cpu_only")]
        model_crons = [j for j in active_crons if not j.get("cpu_only")]
    else:
        cpu_only_crons, model_crons = [], []
    prci_active = _has_active_pr_ci()
    prci = prci_blocking_signal()
    if prci_active:
        if prci == _PRCI_UNREACHABLE:
            prci_blocking = "PR/CI source unreachable — treating as active "\
                "(fail-safe)"
        else:
            prci_blocking = "open PR / active CI run on a tracked repo"
        blocking = f"{prci_blocking}, and {blocking}" if blocking \
            else prci_blocking
    pci = prci_check_state()
    return {
        "blocked_by": blocking,
        "kanban_ok": kc["ok"] if kc else None,
        "kanban_reason": kc["reason"] if kc else "",
        "prci_active": bool(prci_active),
        "prci_ok": (pci or {}).get("ok"),
        "prci_reason": (pci or {}).get("reason") or "",
        "prci_signal": prci if prci_active else None,
        "active_cron_cpu_only": [j.get("name") or j.get("id")
                                 for j in cpu_only_crons],
        "active_cron_model": [j.get("name") or j.get("id")
                              for j in model_crons],
    }


def status_snapshot(cfg=None, block=None, serving_probe=None):
    """Build the ONE status payload shared by the CLI and the API.

    Read-only: never writes autodown.json or the watchdog block. The recorded
    ``state`` is reconciled against the serving layer when it says "down":
    the live 2026-11-18 report showed ``down since 2026-11-05`` for a fleet
    that had been up for days, because ``cycle()`` returns early while
    autodown is disabled and therefore never reached its §8 reconcile. A
    status read must describe reality even when the daemon is disabled, so a
    down record contradicted by a healthy orchestrator is reported as
    ``state: "up"`` with ``state_recorded: "down"`` (and no stale
    ``down_since``); the recorded file stays untouched.

    ``serving_probe`` is injectable for tests; production uses the same
    ``_serving_actually_up`` predicate as cycle()'s reconcile path.
    """
    from . import lifecycle

    cfg = cfg if cfg is not None else load_config()
    block = block if block is not None else lifecycle.load_watchdog_block()
    context = _status_interlock_context()

    recorded_state = cfg.get("state")
    state = recorded_state
    layer_up = None
    state_note = None
    if recorded_state == "down":
        probe = serving_probe or _serving_actually_up
        try:
            layer_up = bool(probe())
        except Exception:
            layer_up = None
        if layer_up is True:
            state = "up"
            state_note = (
                "autodown.json says down but the serving layer is actually "
                "up — reporting the live state (read-only; the file was not "
                "changed)")

    down_since = cfg.get("down_since")
    if state == "up" and recorded_state == "down":
        down_since = None

    status = {
        "enabled": bool(cfg.get("enabled")),
        "state": state,
        # Additive honesty fields: what the file says, where the reported
        # state came from, and the probe result when one was taken.
        "state_recorded": recorded_state,
        "state_source": ("live probe" if state != recorded_state
                         else "autodown.json"),
        "fleet_up": layer_up,
        "idle_minutes": cfg.get("idle_minutes"),
        "last_activity_iso": cfg.get("last_activity_iso"),
        "down_since": down_since,
        "wake_source": cfg.get("wake_source"),
        "reason": cfg.get("reason"),
        "watchdog_blocked": bool(block.get("blocked")),
        "watchdog_intentional": block.get("intentional"),
        "kanban_ok": context.get("kanban_ok"),
        "kanban_reason": context.get("kanban_reason"),
        "blocked_by": context.get("blocked_by"),
        "force_armed": bool(cfg.get("force_armed")),
        "force_armed_overrides": cfg.get("force_armed_overrides") or [],
        "active_cron_cpu_only": context.get("active_cron_cpu_only") or [],
        "active_cron_model": context.get("active_cron_model") or [],
        "prci_active": context.get("prci_active"),
        "prci_ok": context.get("prci_ok"),
        "prci_reason": context.get("prci_reason"),
        "prci_signal": context.get("prci_signal"),
    }
    if state_note:
        status["state_note"] = state_note
    return status


def _reconcile_if_actually_up(serving_path=None, http_check_fn=None):
    """§8 reconcile-to-reality: if state is down but the layer is actually up,
    stop lying and reconcile to the truth. Returns True iff it reconciled.

    Debounced (``RECONCILE_UP_DEBOUNCE`` consecutive up-cycles) so we never
    reconcile while a teardown's slow-draining stop is legitimately in progress
    — the layer must probe UP consistently, not once. Only reached while
    ``state == down`` (cycle() resets this before running).
    """
    global _reconcile_up_streak
    probe = _reconcile_up_fn or _serving_actually_up
    try:
        up = probe(serving_path=serving_path, http_check_fn=http_check_fn)
    except Exception as e:
        # An unexpected exception in the probe must not wedge the cycle.
        log(f"Autodown reconcile probe error: {e}", "ERROR")
        return False
    if not up:
        # Layer not actually up — a real drain is (or may be) still in progress.
        _reconcile_up_streak = 0
        return False
    _reconcile_up_streak += 1
    if _reconcile_up_streak < RECONCILE_UP_DEBOUNCE:
        return False   # not yet sustained — keep waiting
    # Debounce met — the layer is up and stays up. Reconcile to reality.
    _reconcile_up_streak = 0
    _clear_intentional_block(
        reason="autodown: state was down but layer is actually up — reconciled "
               "to reality")
    cfg = load_config()
    cfg["state"] = "up"
    cfg["down_since"] = None
    cfg["reason"] = ("autodown: reconciled to reality — layer is UP despite "
                     "state:down (something outside autodown started it)")
    save_config(cfg)
    # LOUD — a surprise up is exactly the silent half-state §8 forbids.
    log("Autodown RECONCILED: state was down but serving layer is actually up "
        "— cleared intentional block, state=up", "ERROR")
    _notify("HSCC autodown RECONCILED: state was 'down' but serving layer is "
            "actually UP — cleared the intentional block and set state=up. "
            "Something outside autodown started the fleet.",
            "HSCC Autodown — Reconciled to reality", priority="high")
    return True


def _handle_stalled_wake(serving_path=None, http_check_fn=None):
    """Act on a STALLED wake (state=waking, no live lock holder, debounced).

    Called from ``cycle()`` once ``WAKE_STALL_DEBOUNCE`` consecutive waking
    cycles have seen NO live lock holder — the wake process died (the
    reproduced wedge: killed mid-wake, ``state: waking`` + dead holder PID +
    block latched forever). Decide by reality, never leave a latched ``waking``
    suppressing the watchdog:

      * units ACTUALLY HEALTHY ⇒ reconcile: clear the intentional block, set
        ``state: up``, log + notify LOUDLY — the existing reconcile path
        (``_reconcile_if_actually_up``) extended to ``waking``. The fleet is up
        and autodown was lying; the watchdog must supervise what is running.
      * NOT healthy ⇒ resume the wake via ``autoup()`` — idempotent
        (``--ensure`` on already-running units is a no-op), so re-running is
        safe and finishes the interrupted wake.

    Returns True after acting (reconciled or resumed); False if the probe
    itself raised (logged, do not act on an unverifiable signal).

    ``_reconcile_up_fn`` (or the real ``_serving_actually_up``) judges
    "actually up" the same way the ``down`` reconcile does — orchestator head
    node healthy, debounced there. Here the waking-stall debounce already
    supplies the bounded period, so no second streak is required.
    """
    probe = _reconcile_up_fn or _serving_actually_up
    try:
        up = probe(serving_path=serving_path, http_check_fn=http_check_fn)
    except Exception as e:
        log(f"Autodown stalled-wake probe error: {e}", "ERROR")
        return False
    if up:
        # Units are actually healthy — the reconcile path, extended to waking.
        _clear_intentional_block(
            reason="autodown: stalled wake — layer is actually up, reconciled "
                   "to reality")
        cfg = load_config()
        cfg["state"] = "up"
        cfg["down_since"] = None
        cfg["reason"] = ("autodown: reconciled to reality — stalled wake "
                         "(wake process died) but layer is UP despite "
                         "state:waking")
        save_config(cfg)
        # LOUD — the fleet is up while autodown said waking with the watchdog
        # suppressed: exactly the silent half-state §8 forbids.
        log("Autodown RECONCILED: stalled wake (state was waking, holder dead) "
            "but serving layer is actually up — cleared intentional block, "
            "state=up", "ERROR")
        _notify("HSCC autodown RECONCILED: a wake stalled (the wake process "
                "died) but the serving layer is actually UP — cleared the "
                "intentional block and set state=up.",
                "HSCC Autodown — Reconciled to reality", priority="high")
        return True
    # Units NOT healthy — resume the interrupted wake (idempotent).
    _invoke_autoup()
    return True


def _reconcile_stale_intentional_block():
    """Clear a STALE intentional block (state not down/waking but block latched).

    The MIRROR of ``_reconcile_if_actually_up`` (§8). That path fires when
    ``state == "down"`` but the serving layer is actually up; THIS path fires
    when autodown's OWN state says it is NOT in an intentional window (neither
    ``down`` nor ``waking`` — i.e. ``up``/``error``/missing) yet the watchdog
    block is still latched with ``intentional == "autodown"``. Such a marker is
    STALE: autodown is not claiming the layer is intentionally down, so the
    block must not keep suppressing the watchdog.

    This reconciliation is driven by the CONTRADICTION (block intentional ×
    state not down/waking), NOT by one specific state — so it covers the
    reproduced mirror wedge (an interrupted wake leaves ``state: up`` with the
    block latched) AND the ``error`` residual, instead of only the ``down``
    direction the two other reconcile paths handle. A LEGITIMATE in-flight
    teardown (state=down) or wake (state=waking) is never touched here because
    this helper does not run in those states (callers gate on state not in
    down/waking), and the waking window is separately gated on holder liveness.

    Returns True iff it cleared the block.
    """
    from . import lifecycle
    block = lifecycle.load_watchdog_block()
    if block.get("intentional") != "autodown":
        # Not an intentional block — leave it alone. A real breaker latch
        # (blocked but no autodown marker) must NEVER be cleared by reconcile.
        return False
    _clear_intentional_block(
        reason="autodown: stale intentional block — state is neither 'down' "
               "nor 'waking' — reconciled to reality")
    # LOUD — a latched block suppressing the watchdog while autodown says the
    # layer is NOT intentionally down is exactly the silent half-state §8
    # forbids (it is NOT supervised), so it must be unmissable.
    log("Autodown RECONCILED: watchdog block was latched intentional=autodown "
        "but autodown state is not down/waking — cleared the stale block, "
        "normal supervision restored", "ERROR")
    _notify("HSCC autodown RECONCILED: the watchdog block was left latched with "
            "an intentional autodown marker, but autodown state is neither "
            "'down' nor 'waking'. Cleared the stale block so the watchdog "
            "supervises the running cluster again.",
            "HSCC Autodown — Reconciled to reality", priority="high")
    return True


def cycle(kanban_db=None, agents_file=None, now=None, keepalive_ok=None,
          probes=None, prci_checker=None, pauses_directory=None):
    """Idle autodown decision function (Phase 3, §1/§6; Phase 6 probes §1d).

    Called each daemon tick by ``daemon_ops.run_autodown_loop``
    (daemon_ops.py:307-317). Pure-ish and testable: every external input
    (kanban DB, agents.json path, clock) is injectable, and with no args it
    reads the real config from disk and uses the real clock — no running daemon
    required.

    ``pauses_directory=`` is the node-pause overlay's explicit-root seam,
    threaded to the §6.4 keepalive interlock (the only place in this decision
    that reads it). ``None`` — the production posture, and what the daemon loop
    passes — resolves HOME's ``~/.hscc``, the record ``hscc node pause`` writes.
    A test points it at a temp overlay so the operator's real pause is never
    read.

    Decision order:
    1. Disabled ⇒ do nothing (§7 C5, fail-closed).
    2. Phase 6 activity probes ⇒ run FIRST (after the disabled guard) so fresh
       inbound activity resets ``last_activity_iso`` before the window is
       evaluated. Each probe stamps via ``record_activity`` — the single choke
       point (§1d). A raising/broken probe is caught + logged and never breaks
       the cycle.
       ``probes`` (an injectable sequence of zero-arg callables returning True
       if they stamped) defaults to the three real sources: HTTP API request,
       new kanban card / task activity, PR/CI activity.
       Pass ``probes=[]`` to
       run the pure idle evaluation without any source polling.
    3. ``state`` in (``down``, ``waking``) ⇒ wake is Phase 5. Return without
       touching the serving layer.
    4. ``state == down`` ⇒ wake seam (§4): if an activity event arrived since
       we went down, bring the serving layer back up via autoup() (Phase 5,
       called lazily).
    4a. ``state == error`` ⇒ a wake failed to determine any units; autoup has
      cleared the intentional block and released the layer to the watchdog.
      Do nothing (no re-latch, no teardown, no wake seam) — the watchdog
      owns supervision until serving.json is repaired. But defensively
      reconcile the contradiction (clear a stale ``intentional`` block if one
      somehow survives) so supervision can never stay suppressed.
    5. ``state == up`` ⇒ FIRST reconcile the contradiction (§8 mirror): if the
      watchdog block is still latched ``intentional == \"autodown\"``, the
      marker is stale (state is not down/waking) — clear it so the watchdog
      supervises the running cluster again. Then evaluate the full idle
      conjunction (§1/§6). Any single false, or any unverifiable signal, ⇒
      NOT idle ⇒ return without teardown (fail-safe direction is mandatory).
    6. All clear ⇒ teardown the serving layer (Phase 4, called lazily).
    """
    cfg = load_config()
    if not cfg.get("enabled"):
        # §7 C5: OFF by default. Do nothing, never touch the serving layer.
        # EXCEPT the honesty reconcile: a disabled autodown can still carry a
        # stale ``state: down`` from a teardown that happened before it was
        # disabled. The live 2026-11-18 report showed "down since 2026-11-05"
        # for a fleet that had been up for days, because this early return
        # skipped the §8 reconcile. If the layer probes up (debounced), record
        # state up so the file stops lying; nothing is started or stopped.
        if cfg.get("state") == "down":
            try:
                _reconcile_if_actually_up()
            except Exception as e:
                log(f"Autodown disabled-state reconcile error: {e}", "ERROR")
        return

    # Phase 6 activity probes — run after the disabled guard so fresh inbound
    # activity resets last_activity_iso before the window is evaluated. A
    # broken probe is caught + logged, never breaks the cycle.
    if probes is None:
        probes = _default_probes(kanban_db)
    for probe in probes:
        try:
            probe()
        except Exception as e:
            # A broken probe must never break the cycle — log + continue.
            log(f"Autodown activity probe error: {e}", "ERROR")

    # Reload AFTER probes: record_activity (called by a probe) advances
    # last_activity_iso on disk, which the window math and wake seam below must
    # see.
    cfg = load_config()
    state = cfg.get("state")
    if state == "waking":
        global _wake_stall_streak
        # Distinguish a LEGITIMATE in-flight wake from a STALLED one by holder
        # LIVENESS, not wall-clock alone (§8 Fix, extended to waking). autoup
        # holds the autodown O_EXCL lock for the WHOLE duration of a real wake,
        # so a live lock holder means the wake is genuinely making progress —
        # never start a second parallel wake and never reconcile. But when the
        # wake process DIES (the reproduced wedge: killed mid-wake leaves
        # state=waking, a dead holder PID, and the intentional block latched
        # forever while the fleet is actually up), nothing is progressing and
        # cycle() must act after a bounded debounce: reconcile to up if the
        # units are actually healthy, else resume the wake (autoup is
        # idempotent). Never leave a latched waking suppressing the watchdog.
        if _lock_holder_alive():
            # Authentic in-flight wake — reset the stall counter and let it run.
            _wake_stall_streak = 0
            return
        # No live lock holder ⇒ the wake may be stalled. Debounce so a
        # just-transitioning wake is never misread as stalled, then act.
        _wake_stall_streak += 1
        if _wake_stall_streak < WAKE_STALL_DEBOUNCE:
            return
        _wake_stall_streak = 0
        _handle_stalled_wake()
        return
    if state == "down":
        # §8 self-heal: while down, re-assert the intentional watchdog block
        # EVERY cycle so a deleted/corrupt/reset block file can never let the
        # watchdog resurrect a deliberately-down layer (C2).
        try:
            _self_heal_intentional_block()
        except Exception as e:
            # Defensive — a broken block read must not break the cycle.
            log(f"Autodown self-heal block error: {e}", "ERROR")
        # §8 reconcile-to-reality (Fix 2): before the wake seam — if the layer
        # is ACTUALLY up (something outside autodown started it) despite a
        # recorded "down", autodown must NOT keep lying. When it reconciles it
        # clears the intentional block + sets state=up and returns, so it is
        # mutually exclusive with the wake seam below (a layer that is already
        # up does not also need autoup). Debounced so a slow-draining teardown
        # (still answering briefly) is never misread as a reconciliation.
        if _reconcile_if_actually_up():
            return
        # Wake seam (§4): if an activity event arrived since we went down,
        # bring the serving layer back up via autoup(). autoup() is Phase 5;
        # call it lazily (missing ⇒ no-op, raising ⇒ caught + logged), mirroring
        # how _invoke_teardown handles the Phase 4 seam.
        if _fresh_activity_since_down(cfg):
            _invoke_autoup()
        return
    if state == "error":
        # §8 residual: a wake failed to determine ANY units to start and
        # autoup has cleared the intentional block, releasing the layer to
        # ordinary watchdog supervision. cycle() must NOT re-latch the block
        # (that would re-suppress the watchdog with nothing running), must NOT
        # tear down (there is nothing to tear down and the layer may be down),
        # and must NOT run the wake seam (there are no units to start until
        # serving.json is fixed). The watchdog owns supervision; do nothing.
        # BUT reconcile the contradiction path: if the block somehow survives
        # latched with intentional=autodown, clear it so supervision resumes
        # (a stale intentional block must never suppress the watchdog).
        try:
            _reconcile_stale_intentional_block()
        except Exception as e:
            log(f"Autodown stale-block reconcile error: {e}", "ERROR")
        return
    # state == "up": reconcile the contradiction path FIRST — if the watchdog
    # block is still latched with intentional=autodown while state is up (an
    # interrupted wake left it behind), the marker is stale and must be
    # cleared so the watchdog supervises the running cluster again. No
    # debounce needed: the block latch with state=up is a plain contradiction,
    # not a transient (a live wake holds the lock and rides in state=waking,
    # never up). Then evaluate the full idle predicate (§1/§6).
    try:
        _reconcile_stale_intentional_block()
    except Exception as e:
        log(f"Autodown stale-block reconcile error: {e}", "ERROR")
    if not _is_idle(cfg, kanban_db=kanban_db, agents_file=agents_file,
                    now=now, keepalive_ok=keepalive_ok,
                    prci_checker=prci_checker,
                    pauses_directory=pauses_directory):
        # Not idle — no teardown.
        return
    # All interlocks clear ⇒ teardown (Phase 4, called lazily).
    _invoke_teardown()


# ---------------------------------------------------------------------------
# Phase 4 — teardown sequence + watchdog block coordination (§3, §5)
# ---------------------------------------------------------------------------

# Reason string written into the watchdog block on intentional teardown (§3.2).
WATCHDOG_TEARDOWN_REASON = "autodown: intentional idle teardown"


# ---------------------------------------------------------------------------
# Autodown lockfile — atomic O_EXCL mutex between teardown() and autoup()
# ---------------------------------------------------------------------------

def _lock_stale_seconds():
    """How old a lock may be before it is presumed abandoned (§8).

    A teardown or autoup may legitimately hold the lock for up to the wake
    readiness grace window (a model load, ``VLLM_LOAD_GRACE_MINUTES``, default
    20 min) — the longest bounded critical section. Any lock OLDER than that
    window plus a fixed margin is presumed abandoned by a dead/blocked holder
    and is broken, so a crashed process can NEVER deadlock the daemon forever.
    Read at call time so monkeypatching lifecycle is respected.
    """
    from . import lifecycle
    grace = getattr(lifecycle, "VLLM_LOAD_GRACE_MINUTES", 20)
    return int(grace) * 60 + 300   # 20m model-load window + 5m margin


def _lock_holder_alive(lock_path=None):
    """Is the lock's RECORDED holder PID a live process? True/False/None.

    Returns:
      * True  — a live holder PID was parsed and the process exists.
      * False — a holder PID was parsed and the process is PROVABLY dead
                (``ProcessLookupError`` => POSIX ``kill(pid, 0)`` says no such
                process). A dead holder can never block the daemon.
      * None  — indeterminate: lock absent / unreadable / no parseable
                ``pid=`` (a holder on ANOTHER host, or a legacy/foreign lock).
                The caller must fall back to another rule (the age rule).

    ``os.kill(pid, 0)`` is a pure liveness probe (POSIX signal 0) — it sends
    no signal, it only checks existence/permission. ``PermissionError`` means
    the process exists but is owned by another user — treat as alive (do NOT
    break a lock merely because we may not own its holder).
    """
    path = lock_path or AUTODOWN_LOCK
    try:
        with open(path) as f:
            content = f.read()
    except OSError:
        return None   # absent/unreadable ⇒ cannot adjudicate liveness
    m = re.search(r"\bpid=(\d+)", content)
    if not m:
        return None   # unparseable/missing pid ⇒ age-rule fallback
    pid = int(m.group(1))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False  # provably dead
    except PermissionError:
        return True   # exists, owned by another user — treat as alive
    except OSError:
        return None   # indeterminate (unsupported platform) ⇒ age-rule fallback
    return True


def _lock_is_stale(now):
    """True iff the EXISTING autodown lock is abandoned (broken before retry).

    Evidence priority (holder liveness FIRST, then the age fallback):
      1. Holder PID PROVABLY DEAD ⇒ stale IMMEDIATELY, regardless of age — a
         dead holder must never block the daemon (the reproduced defect: a
         killed wake left ``state: waking`` + a dead holder PID for 20+ min).
      2. Holder PID ALIVE ⇒ NOT stale — an in-flight teardown/autoup is making
         progress; respect it (a live holder must never be interrupted).
      3. Indeterminate (no lock, unreadable, unparseable pid — e.g. a holder
         on ANOTHER host) ⇒ fall back to the age rule (``_lock_stale_seconds``).
    """
    alive = _lock_holder_alive()
    if alive is True:
        return False
    if alive is False:
        return True
    # alive is None — cannot adjudicate by liveness ⇒ age rule.
    try:
        age = now - os.path.getmtime(AUTODOWN_LOCK)
    except OSError:
        age = None
    return age is not None and age > _lock_stale_seconds()


def _acquire_lock(now=None):
    """Atomically acquire the autodown O_EXCL lockfile (§8).

    Returns True on success (the lock is now held by this process), or False
    if another teardown/autoup holds it (busy). A stale lock — one whose
    RECORDED HOLDER PID IS PROVABLY DEAD, or (fallback) older than
    ``_lock_stale_seconds()`` for an indeterminate holder — is broken
    (unlinked) and acquire is retried once before giving up, so the daemon can
    never deadlock forever. A LIVE holder is NEVER broken, no matter its age:
    liveness, not wall-clock, is what distinguishes \"in-flight\" from \"stalled\".
    """
    import time
    now = now if now is not None else time.time()
    # The lock's parent dir (~/.hscc) may not exist on a fresh machine; create
    # it lazily like save_config does, so os.open(O_CREAT) never raises.
    try:
        os.makedirs(os.path.dirname(AUTODOWN_LOCK) or ".", exist_ok=True)
    except OSError:
        return False
    try:
        fd = os.open(AUTODOWN_LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        # Already held — is it stale (abandoned by a dead/indeterminate holder)?
        if not _lock_is_stale(now):
            return False  # live lock held by a concurrent teardown/autoup
        # Stale — break it and retry once. If the retry still races another
        # acquirer, report busy.
        try:
            os.unlink(AUTODOWN_LOCK)
        except OSError:
            return False
        try:
            fd = os.open(AUTODOWN_LOCK,
                         os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            return False
    # Record the holder's pid + acquire time for diagnostics / staleness.
    try:
        os.write(fd, f"pid={os.getpid()} acquired={now}".encode())
    except OSError:
        pass
    os.close(fd)
    return True


def _release_lock():
    """Release the autodown lockfile if it exists. Never raises.

    Called on EVERY exit path (success and failure/abort alike) via the
    callers' ``finally``, so a lock is never leaked — a leaked lock would
    otherwise wedge the daemon (the exact failure §8 guards against).
    """
    try:
        if os.path.exists(AUTODOWN_LOCK):
            os.unlink(AUTODOWN_LOCK)
    except OSError:
        pass


def _build_teardown_plan(serving):
    """Full-fleet teardown plan — the ENTIRE serving layer goes down (§3).

    **Fleet down powers EVERYTHING down** — orchestrator AND keepalive AND
    non-keepalive workers. This REVERSES the earlier C4 keepalive exemption
    (operator decision): powering the whole serving layer down is the point of
    the feature. The raw stop string is built by the shared
    ``serving.fleet_down_cmd()`` (``sparkrun stop --all``) — the single source
    of truth autodown shares with the ``hscc cluster down`` CLI wrapper — so
    autodown no longer constructs its own per-unit sparkrun stop strings.

    Returns a single-entry list (the one fleet-down stop), whose entry carries
    the full verify set so teardown can confirm EVERY unit's head node went
    down::

        [{"kind": "fleet", "cmd": ["sparkrun","stop","--all"],
          "verify": [{"nodes": [...], "port": 8000, "unit_id": "orch"}, ...]}]

    ``serving`` is the parsed serving.json dict (None/absent ⇒ [], fail-safe:
    stop nothing).
    """
    if not isinstance(serving, dict):
        return []
    from .serving import fleet_up_plan, fleet_down_cmd
    verify = fleet_up_plan(serving)   # every unit, in fleet-up order
    if not verify:
        return []
    return [{
        "kind": "fleet",
        "nodes": sorted({n for e in verify for n in e["nodes"]}),
        "port": None,
        "unit_id": "fleet",
        "cmd": fleet_down_cmd(),
        "verify": [
            {"nodes": e["nodes"], "port": e["port"], "unit_id": e["unit_id"]}
            for e in verify
        ],
    }]


def _probe_down(node, port, http_check_fn):
    """True iff ``node:port`` no longer responds (verify-down, §3.4)."""
    try:
        res = http_check_fn(f"http://{node}:{port}/health", timeout=5)
        # Down means NOT ok — the unit is no longer answering. A probe that
        # itself errors (returns not-ok) counts as down for verification.
        return not bool(res.get("ok"))
    except Exception:
        # Unreachable / probe error ⇒ treat as down (the unit is not answering).
        return True


def _record_failure(cfg_msg):
    """Persist a teardown failure/cancel into autodown.json (§8).

    Sets ``state`` to reflect reality — the layer is NOT fully down — so
    ``classify()`` (autodown.py:191) routes the watchdog to ``should_be_up``
    (resume supervision / heal) rather than a silently-broken ``expected_down``.
    """
    cfg = load_config()
    cfg["state"] = "up"
    cfg["down_since"] = None
    cfg["reason"] = cfg_msg
    save_config(cfg)


def _notify(msg, title, priority="normal"):
    """Best-effort operator notify (desktop). Never raises."""
    try:
        send_macos_notification(title, msg, priority=priority)
    except Exception:
        pass


def _rollback_block(original_block):
    """Restore the pre-teardown watchdog block (§3/§8 rollback).

    Wipes the ``intentional`` marker and returns ``blocked``/``reason``/
    ``blocked_at`` to their pre-teardown values (as the watchdog left them), so
    the watchdog resumes ordinary supervision and can heal whatever partial
    state a failed/cancelled teardown left behind. A half-down cluster with a
    latched intentional block is the worst possible state — never leave it.
    """
    from . import lifecycle
    lifecycle.save_watchdog_block(original_block)


def teardown(serving_path=None, run_cmd_fn=None, kanban_db=None,
             agents_file=None, now=None, keepalive_ok=None,
             http_check_fn=None, lock_now=None, prci_checker=None,
             pauses_directory=None):
    """Execute the idle teardown sequence (§3/§5), under the autodown lock.

    Entry point wraps the real sequence in the autodown O_EXCL lockfile so
    teardown is mutually exclusive with autoup (a ``hscc autodown wake`` must
    never race an in-flight teardown) and with a second teardown (§8
    double-teardown). The lock is released on EVERY exit path (success,
    abort, busy, failure) so it can never leak and wedge the daemon.

    Two gates run before any stop is issued:
      * ``state == "down"`` ⇒ the layer is already down — re-issuing stops
        would be pointless and would race a concurrent wake. Return ``busy``.
      * another teardown/autoup holds the lock ⇒ ``busy``.

    The sequence itself (inside the lock) is ordered per §3/§5 (C2), and each
    step is logged via daemon_ops.log:

      1. Re-verify idle (§6 last-line guard): re-run the full ``_is_idle``
         conjunction. If anything changed since the timer decided ⇒ ABORT,
         NO stops issued.
      1a. Build the teardown plan. An EMPTY plan means we cannot determine
          what to tear down (serving.json missing/corrupt ⇒ ``load_serving``
          returned None) ⇒ ABORT before writing the block. Never record
          ``down`` having stopped nothing (§8 — no silent half-state).
      1b. Assert the C4 keepalive invariant: no keepalive node may appear in
          the teardown node set. If a future co-located config would make us
          stop a keepalive unit, ABORT loudly rather than trusting topology.
      2. Write the watchdog block BEFORE stopping anything (§3.2, C2):
         ``blocked:true``, reason §3.2, ``blocked_at: now``, and the NEW field
         ``intentional: "autodown"``. Block first, THEN stop — stopping first
         lets the watchdog resurrect units mid-teardown (has actually happened).
      3. Stop the ENTIRE fleet — ONE `sparkrun stop --all` (built by the shared
         serving.fleet_down_cmd(), the wrapper's source of truth). Powers ALL
         serving units down — orchestrator AND keepalive AND non-keepalive
         workers (reverses the earlier C4 keepalive exemption).
      4. Verify down: confirm every unit's head port no longer responds (§3.4).
      5. Record state: ``autodown.json`` ⇒ ``state:"down"``, ``down_since``,
         ``reason``. (``intentional:"autodown"`` lives in the WATCHDOG BLOCK
         file only — one source of truth per fact.)
      6. Notify the operator (desktop; CPU-side).

    All external side-effects are injectable (serving.json path, command
    runner, health probe, kanban/agents/clock/keepalive inputs) so tests run
    with fakes and ZERO real commands — this never touches the live cluster.

    ``pauses_directory=`` must be threaded to step 1 below, not just to
    ``cycle()``: step 1 re-runs the whole idle conjunction, and the §6.4
    interlock has to read the SAME overlay the timer read. Without it a parked
    keepalive unit would clear ``cycle()`` and then abort here — after the
    timer already decided — which is a worse half-fix than never having had the
    seam at all. Note this is the interlock's root only: the STOP path skips
    nothing (a parked unit is stopped like any other; see the NODE-PAUSE SKIP
    SEAM note above ``_parked_nodes``).

    ``cancel_requested`` in autodown.json is re-checked BEFORE each stop; if
    set, we stop cleanly, roll the block back, and report ``cancelled`` (§6).

    Returns a result dict with ``result`` in
    (``down`` | ``aborted`` | ``busy`` | ``cancelled`` | ``failed`` |
    ``no-targets``) plus ``issued`` (the list of stop commands actually
    issued) and the original ``plan``.
    """
    if not _acquire_lock(now=lock_now):
        log("Autodown teardown: autodown.lock held by another teardown/autoup "
            "— returning busy (no stops issued)")
        return {"result": "busy", "issued": [], "plan": []}
    try:
        return _teardown_locked(serving_path=serving_path,
                                run_cmd_fn=run_cmd_fn, kanban_db=kanban_db,
                                agents_file=agents_file, now=now,
                                keepalive_ok=keepalive_ok,
                                http_check_fn=http_check_fn,
                                prci_checker=prci_checker,
                                pauses_directory=pauses_directory)
    finally:
        _release_lock()


def _teardown_locked(serving_path=None, run_cmd_fn=None, kanban_db=None,
                     agents_file=None, now=None, keepalive_ok=None,
                     http_check_fn=None, prci_checker=None,
                     pauses_directory=None):
    """The teardown sequence itself, run while holding the autodown lock.

    Split out of ``teardown()`` so the O_EXCL lock acquisition + release live
    in exactly two places (the wrapper's begin / ``finally``) and every gate
    and early-return here runs under the lock. All existing behavior
    (ordering, block-before-stop, cancel, rollback) is unchanged; only the
    state gate, empty-plan abort, and keepalive-invariant abort (§8) are new.
    """
    from . import lifecycle   # noqa: F401  (used via module)
    from . import serving as serving_mod
    from .util import http_check as _util_http_check, run_cmd as _util_run_cmd

    run_cmd = run_cmd_fn or _util_run_cmd
    http_check = http_check_fn or _util_http_check
    serving = serving_mod.load_serving(serving_path)

    # -- 0. State gate (§8 double-teardown) -------------------------------
    # Re-check state UNDER the lock so the check is atomic with a concurrent
    # autoup (which also holds the lock to write its result). If the layer is
    # already recorded down, there is nothing to tear down — re-issuing stops
    # would be pointless and would race a wake already in progress.
    cfg = load_config()
    if cfg.get("state") == "down":
        log("Autodown teardown: state is already \"down\" — returning busy "
            "(no stops issued)")
        _notify("Autodown teardown skipped: serving layer is already down",
                "HSCC Autodown", priority="normal")
        return {"result": "busy", "issued": [], "plan": []}

    # -- 1. Re-verify idle (§6 last-line guard) ---------------------------
    # Re-run the FULL idle conjunction. If anything changed since the timer
    # decided (a card arrived, an agent went busy, the window reset, a
    # keepalive unit went sick, a PR/CI went live), ABORT — no stops issued.
    # ``pauses_directory`` goes to the §6.4 interlock so this re-check reads the
    # SAME pause overlay ``cycle()`` read (a unit the operator parked is not a
    # sick unit — see ``teardown``'s note). It reaches the INTERLOCK only:
    # nothing here or below consults the overlay to skip a stop, and a parked
    # unit is stopped by the fleet-down exactly like any other.
    if not _is_idle(cfg, kanban_db=kanban_db, agents_file=agents_file,
                    now=now, keepalive_ok=keepalive_ok,
                    prci_checker=prci_checker,
                    pauses_directory=pauses_directory):
        msg = "Autodown teardown ABORTED: idle predicate no longer holds " \
              "(work/activity arrived)".strip()
        log(msg, "ERROR")
        _notify(msg, "HSCC Autodown Aborted", priority="high")
        return {"result": "aborted", "issued": [], "plan": []}

    # Build the teardown plan (the ENTIRE fleet — all units go down).
    plan = _build_teardown_plan(serving)

    # -- 1a. EMPTY plan ⇒ abort before writing the block (§8) -------------
    # An empty plan means we could not determine what to tear down
    # (serving.json missing/corrupt ⇒ load_serving returned None ⇒
    # _build_teardown_plan returned []). Issuing ZERO stops yet recording
    # state:"down" would mark the still-running orchestrator down with the
    # block latched — a silent half-state (audit F4). ABORT instead, before
    # touching the block, so the watchdog keeps supervising reality.
    if not plan:
        msg = ("Autodown teardown ABORTED: empty teardown plan — cannot "
               "determine what to tear down (serving.json missing/corrupt?)")
        log(msg, "ERROR")
        _notify(msg, "HSCC Autodown Aborted", priority="high")
        return {"result": "no-targets", "issued": [], "plan": []}

    # -- 1b. (removed) C4 keepalive-overlap abort guard ---------------------
    # Previously this aborted when a keepalive node appeared in the teardown
    # set. With the fleet-down decision (PART 2) keepalive units are NO LONGER
    # exempt — ``sparkrun stop --all`` takes the ENTIRE serving layer down,
    # including keepalive units. The old guard would abort on EVERY teardown
    # (the fleet stop always touches keepalive nodes), so it is removed. The
    # ``keepalive_ok`` INTERLOCK (a sick fleet aborts teardown) is kept — see
    # _default_keepalive_ok — that is a "don't shut down mid-problem" signal,
    # not an exemption.

    # -- 2. Write the watchdog block BEFORE stopping anything (§3.2, C2) ----
    # Snapshot the current block so a failure/cancel can roll it back and hand
    # supervision back to the watchdog untouched (§3/§8). Block first, THEN
    # stop — stopping first would let the watchdog resurrect units mid-teardown.
    block = lifecycle.load_watchdog_block()
    original_block = dict(block)
    block["blocked"] = True
    block["reason"] = WATCHDOG_TEARDOWN_REASON
    block["blocked_at"] = now_iso()
    block["intentional"] = "autodown"    # new field (§5)
    lifecycle.save_watchdog_block(block)
    log("Autodown: watchdog block written (intentional teardown)")

    # -- 3. Stop the ENTIRE fleet — ONE `sparkrun stop --all` ---------------
    # The plan is a single fleet-down stop covering ALL units (orchestrator +
    # keepalive + non-keepalive workers). The command was built by the shared
    # ``serving.fleet_down_cmd()`` — the wrapper's source of truth — so
    # autodown no longer builds raw per-unit sparkrun stop strings. Cancel is
    # still honored: re-check ``cancel_requested`` before issuing the stop, and
    # if set, roll back + record + return cancelled.
    issued = []
    for entry in plan:   # exactly one entry (the fleet stop)
        # Re-check cancel_requested BEFORE the stop (§6 manual abort).
        if load_config().get("cancel_requested"):
            _rollback_block(original_block)
            _record_failure("teardown cancelled by operator")
            log("Autodown teardown CANCELLED mid-way; block rolled back")
            _notify("HSCC autodown: teardown CANCELLED mid-way — block rolled "
                    "back so the watchdog resumes supervision",
                    "HSCC Autodown Cancelled", priority="normal")
            return {"result": "cancelled", "issued": issued, "plan": plan}
        # `sparkrun stop --all` is also NOT a quick status call: it tears down
        # the whole fleet and a graceful container stop can take a while. An
        # explicit, generous timeout here (well above run_cmd's 30s default) is
        # what keeps a slow stop from being killed mid-way and misread as a
        # hard failure — the mirror-image of the autoup start bug.
        res = run_cmd(entry["cmd"], timeout=180)
        issued.append({"kind": entry["kind"], "nodes": entry["nodes"],
                       "port": entry["port"], "cmd": entry["cmd"],
                       "ok": bool(res.get("ok"))})
        if not res.get("ok"):
            return _handle_stop_failure(entry, res, original_block, issued,
                                        plan)
        log(f"Autodown: stopped {entry['kind']} unit {entry['unit_id']}")

    # -- 4. Verify down (§3.4) — confirm every unit's head no longer responds.
    # Best-effort confirmation: the issued ``sparkrun stop --all`` is
    # authoritative; a still-responding probe is a warning, not a reason to
    # refuse to record the intentional down (the block gates the watchdog
    # either way). Probes each unit's HEAD node (nodes[0]) — multi-node/TP
    # spans serve through their head only, reusing the fleet-up plan's shape.
    all_down = True
    verify = plan[0]["verify"] if plan else []
    for v in verify:
        if not _probe_down(v["nodes"][0], v["port"], http_check):
            all_down = False
            log(f"Autodown verify-down: WARN {v['nodes'][0]}:"
                f"{v['port']} still responding after stop", "WARN")
    if all_down:
        log("Autodown: all serving units verified down")
    else:
        log("Autodown: verify-down found some ports still responding (warned)",
            "WARN")


    # -- 5. Record state: down (§3.5) ---------------------------------------
    cfg = load_config()
    cfg["state"] = "down"
    cfg["down_since"] = now_iso()
    cfg["reason"] = "autodown: intentional idle teardown"
    cfg["cancel_requested"] = False
    # NOTE: no ``intentional`` field here — that marker belongs to the
    # watchdog-block file only (one source of truth per fact, §3.5).
    save_config(cfg)
    log("Autodown: recorded state=down")

    # -- 5a. Clear the post-boot expected_up marker (t_576964d5) -----------
    # A teardown is INTENTIONAL down: after this, the post-boot pass must
    # never relaunch anything on a reboot. The gate order already protects the
    # window while the block is latched (classify() reads the block + this
    # state); this clear is what keeps the protection TRUE even after a later
    # wake attempt clears the block (block cleared + state down = healthy →
    # the watchdog resumes — an old marker would then look relaunchable).
    # Fail-soft: a marker problem never blocks the teardown.
    try:
        from . import post_boot as _pb
        _pb.clear_expected_up("autodown: intentional idle teardown")
    except Exception as e:
        log(f"Autodown: post_boot marker clear failed ({e}) — gate order "
            f"still protects this window", "WARN")

    # -- 6. Notify the operator (desktop) -----------------------------------
    _notify("HSCC serving layer brought DOWN by idle autodown "
            "(entire fleet — orchestrator AND keepalive workers stopped)",
            "HSCC Autodown — Serving Down", priority="high")
    return {"result": "down", "issued": issued, "plan": plan}


def _cmd_error_text(res, cap=500):
    """Combine a command's stdout + stderr for the reason/log (PART 3).

    ``res`` is a run_cmd result dict. Stdout and stderr are both captured so a
    failure is diagnosable without a manual probe — the recorded reason was
    previously empty because only ``output`` (stdout) was read and the failing
    ``sparkrun`` command emitted its diagnostic on stderr. Returns a single
    trimmed string (capped at ``cap`` chars) with the non-empty parts joined by
    a newline; empty if both are missing.
    """
    parts = []
    for k in ("output", "stderr"):
        v = res.get(k)
        if v:
            parts.append(str(v))
    return "\n".join(parts)[:cap]


def _handle_stop_failure(entry, res, original_block, issued, plan):
    """Roll back + record + notify on a failed stop (§8 teardown-fails).

    A stop failure must NOT leave a half-torn cluster with the block latched:
    roll the block back (clear intentional) so the watchdog resumes and can
    heal the remaining units, record the failure in autodown.json (state is
    reality — not fully down), and notify.
    """
    _rollback_block(original_block)
    out = _cmd_error_text(res)
    _record_failure(
        f"teardown failed stopping {entry['kind']} unit {entry['unit_id']}: {out}")
    log(f"Autodown teardown FAILED at {entry['kind']} unit "
        f"{entry['unit_id']} ({out}); block rolled back — watchdog resuming",
        "ERROR")
    _notify(f"HSCC autodown: teardown FAILED stopping {entry['kind']} unit "
            f"{entry['unit_id']} — block rolled back so the watchdog can heal "
            f"the remaining units",
            "HSCC Autodown Teardown Failed", priority="high")
    return {"result": "failed", "failed_at": entry["unit_id"],
            "issued": issued, "plan": plan}


# ---------------------------------------------------------------------------
# Phase 5 — autoup() wake sequence + cycle wake seam (§4, §5/§4.5, §8)
# ---------------------------------------------------------------------------

# Default interval between readiness polls during a wake (§4.4). Injectable in
# tests so they never sleep.
READY_POLL_INTERVAL = 5


def _fresh_activity_since_down(cfg):
    """True iff an activity event arrived AFTER the cluster went down (§4).

    The wake seam's trigger: ``last_activity_iso`` vs ``down_since`` —
    ``record_activity()`` (Phase 1) is the single choke point every activity
    source stamps, and ``down_since`` is when teardown confirmed the layer down
    (§3.5). Any activity stamped after that point means a fresh inbound event
    wants serving back up.

    Fail-safe (never auto-wake on an unverifiable signal): if either timestamp
    is absent/unparseable we return False — we only auto-wake on a positively
    verifiable fresh-activity signal.
    """
    down = _parse_iso(cfg.get("down_since"))
    last = _parse_iso(cfg.get("last_activity_iso"))
    if down is None or last is None:
        return False  # can't verify fresh activity ⇒ don't auto-wake
    return last > down


def _invoke_autoup():
    """Drive ``autoup()`` lazily — the Phase 5 seam.

    Mirrors ``_invoke_teardown`` (autodown.py:353): if autoup is not yet
    defined (Phase 5 missing) it is a no-op; a raising autoup is caught + logged
    so the cycle keeps running.
    """
    autoup = globals().get("autoup")
    if autoup is None:
        return  # Phase 5 not implemented yet → no wake to run
    try:
        autoup()
    except Exception as e:
        log(f"Autodown autoup error: {e}", "ERROR")

# The readiness deadline for a wake reuses the watchdog's model-load grace
# window (lifecycle.py:125, VLLM_LOAD_GRACE_MINUTES default 20 — model load is
# genuinely slow). Read at CALL time via a function so monkeypatching the env /
# lifecycle attribute is respected, matching how lifecycle reads it.
def _wake_ready_grace_minutes():
    from . import lifecycle
    return getattr(lifecycle, "VLLM_LOAD_GRACE_MINUTES", 20)


def _build_wake_plan(serving):
    """Ordered start commands for EVERY serving.json unit (orchestrator FIRST,
    then workers sorted by id) — the full fleet-up set (§4).

    **Fleet-up restores the WHOLE serving layer**, including keepalive units.
    It delegates to the shared ``serving.fleet_up_plan()`` builder — the same
    single source of truth the ``hscc cluster up`` CLI wrapper uses — so
    autodown no longer constructs its own raw per-unit sparkrun start strings
    and does not invent a new start mechanism. Orchestrator FIRST (there is no
    in-flight request when waking from zero), then workers. This is the exact
    set ``_build_teardown_plan``'s verify set derives from, so what comes UP
    equals what went DOWN.

    Each entry: ``{"kind", "nodes", "port", "unit_id", "cmd"}`` (similar shape
    to the old wake plan, with ``keepalive`` retained on the entry).
    """
    if not isinstance(serving, dict):
        return []
    from .serving import fleet_up_plan
    return fleet_up_plan(serving)


# ---------------------------------------------------------------------------
# NODE-PAUSE SKIP SEAM (feature 2.17.3, t_af9901e2)
# ---------------------------------------------------------------------------
#
# WHY A WAKE MUST ASK THE OVERLAY
# -------------------------------
# ``node_pauses`` is the operator's one durable way to park a node "without
# touching any config", and a wake is the path that would silently undo it: the
# wake command is ``sparkrun run … --ensure``, whose whole point is to make the
# declared workload exist again. So a pause that the wake does not honour is not
# a paused node, it is a node the operator parked and the daemon walked back into
# service — the exact failure ``node_pauses``' module docstring exists to remove
# ("the watchdog then heals the paused unit back to life on top of whatever the
# node is now running"). Every ensure/relaunch action in this module therefore
# has to consult the overlay before it issues a start.
#
# ``paused_nodes()`` / ``covering()``, NEVER ``paused()``
# ------------------------------------------------------
# A pause record is keyed by the host it was issued against and lists the rest of
# the unit's span in ``span_nodes``. A tensor-parallel unit across .244+.246 stops
# as ONE thing, so a seam that asked ``paused()`` for each plan node would happily
# re-issue the orchestrator on its TP peer. ``paused_nodes()`` is the documented
# one-call form for a seam about to loop over the fleet (keyed hosts ∪ their span
# nodes), which is exactly this shape — and it is resolved ONCE per wake pass,
# both because that is the loop the function is written for and because a wake
# must not see the overlay change halfway through its own plan.
#
# WHY THE TEARDOWN STOP IS *NOT* SKIPPED
# -------------------------------------
# Only starts skip. Stopping a paused unit is harmless (it is already down) and
# refusing it would leave a unit RUNNING on a node the operator parked — the
# mirror-image of the bug this seam closes. A park that wants to survive a
# teardown does not need autodown to hold its stop back; it needs the record, and
# the record already exists by then.
#
# FAIL-OPEN ON AN UNREADABLE OVERLAY, LOUDLY
# -----------------------------------------
# ``node_pauses.load()`` cannot raise by construction (missing file ⇒ no pauses;
# corrupt file ⇒ no pauses + WARN), so anything escaping the read here is a bug
# in the overlay module, not a pause signal. Failing CLOSED on it — skipping every
# unit — would mean a broken overlay file permanently disables the fleet's only
# automatic wake path, an outage strictly worse than the one bad start it might
# prevent. So an exception is logged as an ERROR naming the risk, and the plan
# proceeds exactly as it did before this seam existed.
#: What a failed overlay read costs each seam, for the ERROR line it logs.
#: Two seams read the overlay and they fail in OPPOSITE directions on purpose
#: (see the notes above each caller), so one message would lie about the risk.
_PARKED_READ_RISK = {
    "wake": "proceeding with the FULL wake plan; a parked node may be "
            "relaunched. Check ~/.hscc/node_pauses.json",
    # t_eec97ea8: for the §6.4 interlock the conservative action is the other
    # way round — exempt NOTHING, i.e. keep behaving exactly as before the
    # seam existed, rather than permitting a teardown on an unverified signal.
    "keepalive interlock": "exempting NOTHING from the keepalive interlock; a "
                           "parked keepalive unit will still abort teardown. "
                           "Check ~/.hscc/node_pauses.json",
}

#: The ``context`` the §6.4 teardown interlock names when it reads the overlay.
KEEPALIVE_INTERLOCK_CONTEXT = "keepalive interlock"


def _parked_nodes(pauses_directory=None, context="wake"):
    """Every node the pause overlay currently holds; ``set()`` when none.

    ``pauses_directory`` is ``node_pauses``' explicit-root seam (same convention
    as ``cron_watchers``): a root threaded in as a parameter, never read out of
    an environment variable, so a test points it at a temp overlay and the
    operator's real ``~/.hscc/node_pauses.json`` is never read or written. With
    no root named it resolves HOME's ``~/.hscc`` — the record the CLI writes and
    the daemon reads.

    ``context`` names the calling seam in the unreadable-overlay ERROR, so the
    line states the risk that seam actually runs (``_PARKED_READ_RISK``). Both
    contexts return the empty set on a failed read — that is fail-OPEN for the
    wake (the full plan proceeds) and fail-CLOSED for the interlock (nothing is
    exempted, so the conservative pre-seam behaviour stands).
    """
    from . import node_pauses
    try:
        return set(node_pauses.paused_nodes(pauses_directory))
    except Exception as e:  # noqa: BLE001 - see FAIL-OPEN note above
        log(f"Autodown {context}: node-pause overlay unreadable "
            f"({type(e).__name__}: {e}) — "
            f"{_PARKED_READ_RISK.get(context, _PARKED_READ_RISK['wake'])}",
            "ERROR")
        return set()


def _partition_wake_plan(plan, pauses_directory=None):
    """Split a wake plan into ``(startable, parked)`` by the pause overlay.

    ``parked`` is ``[(entry, [blocked_nodes…]), …]`` in plan order, so a caller
    can report WHICH node of the unit is parked, not just that it was skipped.
    A unit whose span contains even ONE parked node is parked as a whole: the
    span is one workload and cannot come up around its own missing member
    (``sparkrun run --ensure`` on a two-host span with one host held is a
    half-started unit, not a partial success).
    """
    held = _parked_nodes(pauses_directory)
    if not held:
        return list(plan or []), []
    startable, parked = [], []
    for entry in (plan or []):
        blocked = [n for n in (entry.get("nodes") or []) if n in held]
        if blocked:
            parked.append((entry, blocked))
        else:
            startable.append(entry)
    return startable, parked


def _all_units_ready(plan, http_check_fn):
    """True iff EVERY unit in ``plan`` answers healthy on its port (§4.4).

    A unit is ready when ``GET http://<nodes[0]>:<port>/health`` returns ok.
    ``plan`` is the FULL fleet-up set (orchestrator + keepalive + non-keepalive
    workers); each unit's HEAD node (nodes[0]) is probed — multi-node/TP spans
    serve through their head only, so a TP peer is never probed standalone.
    An unreachable/probe-error unit is NOT ready.
    """
    for entry in plan:
        try:
            res = http_check_fn(
                f"http://{entry['nodes'][0]}:{entry['port']}/health", timeout=5)
            if not res.get("ok"):
                return False
        except Exception:
            return False
    return True


def _wait_ready(plan, http_check_fn=None, clock=None, timeout_seconds=None,
                sleep_fn=None):
    """Poll each unit's port until healthy or the readiness deadline (§4.4).

    Returns ``(ready_unit_ids, ok)``: ``ready_unit_ids`` is the ordered list of
    units confirmed healthy; ``ok`` is False when the deadline passed with some
    unit still not ready (readiness timeout, §8 wake-fails).

    Injectable so tests never sleep: ``clock()`` returns the current time
    (default time.monotonic), ``sleep_fn(seconds)`` is the poll wait (default
    ``time.sleep``; tests pass a no-op / advancing fake), ``http_check_fn`` is
    the health probe (default util.http_check), and ``timeout_seconds`` caps
    the window (default ``VLLM_LOAD_GRACE_MINUTES * 60``).
    """
    import time
    http_check = http_check_fn or _util_http_check_probe()
    clock = clock or time.monotonic
    sleep_fn = sleep_fn or time.sleep
    if timeout_seconds is None:
        timeout_seconds = _wake_ready_grace_minutes() * 60
    deadline = clock() + timeout_seconds

    ready = []
    # Units whose readiness probe raised — logged ONCE each so a broken probe
    # is visible instead of silently busy-spinning the full grace window. A
    # set (not a bool) gives per-unit diagnostics while staying bounded: every
    # probe that raises every round logs exactly one line, never a flood.
    logged_raises = set()
    while True:
        for entry in plan:
            if entry["unit_id"] in ready:
                continue
            try:
                res = http_check(
                    f"http://{entry['nodes'][0]}:{entry['port']}/health",
                    timeout=5)
                if res.get("ok"):
                    ready.append(entry["unit_id"])
            except Exception as e:
                # Not ready this round — keep polling. But surface the first
                # failure per unit so a probe that raises EVERY round does not
                # look like "the model is just slow" for the whole 20-minute
                # grace window with zero diagnostics (real defect fixed here).
                if entry["unit_id"] not in logged_raises:
                    log(
                        "Autodown _wait_ready: readiness probe for "
                        f"{entry['unit_id']} raised: {e}",
                        "WARN",
                    )
                    logged_raises.add(entry["unit_id"])
        if all(e["unit_id"] in ready for e in plan):
            return ready, True
        if clock() >= deadline:
            return ready, False
        sleep_fn(READY_POLL_INTERVAL)


def _util_http_check_probe():
    """Deferred import of util.http_check (avoids import churn at module top)."""
    from .util import http_check
    return http_check


def _clear_intentional_block(reason=None):
    """Clear the watchdog's intentional-autodown block so it resumes supervision.

    Sets ``blocked: false``, removes ``intentional``, and clears ``failures``,
    restoring the watchdog to ordinary supervision (§4.5 / §5 transition
    "Serving verified up → clear block"). Used on BOTH a successful wake (after
    readiness confirmed) and a failed wake (§8: clear ``intentional`` so the
    watchdog resumes and can heal).
    """
    from . import lifecycle
    block = lifecycle.load_watchdog_block()
    block["blocked"] = False
    block.pop("intentional", None)
    block.setdefault("failures", []).clear()
    if reason:
        block["reason"] = reason
    lifecycle.save_watchdog_block(block)
    return block


def _record_wake_failure(msg, state="up"):
    """Persist a wake failure into autodown.json (§8 wake-fails).

    Sets ``state`` to reflect reality — the layer is NOT confirmed up — and
    records ``reason`` so ``hscc autodown status`` is an honest report an
    operator can act on. ``wake_source``/``wake_at`` are KEPT so the operator
    can still see what triggered the wake.

    The ``state`` written is a judgment call per failure path:
      * "up" (default) — the start-failed / readiness-timeout paths DID
        start (or partially start) units, so the layer is best described as
        "not confirmed down; the block is cleared and the watchdog owns
        supervision" (the §8 ``up-or-error`` semantic).
      * "error" — the empty-wake-plan path started NOTHING, so claiming
        ``up`` would be an aspiration, not reality. ``"error"`` is the honest
        label (layer not up; autodown has released it to the watchdog).
    """
    cfg = load_config()
    cfg["state"] = state
    cfg["reason"] = msg
    save_config(cfg)


def _record_wake_success():
    """Persist the resumed-up state into autodown.json (§4.6).

    Sets ``state: \\\"up\\\"`` and clears the ``wake`` bookkeeping (``wake_source``,
    ``wake_at``) plus ``down_since`` — the wake is done, the trigger no longer
    needs to be surfaced, and ``down_since`` (set iff the fleet is down/waking)
    is no longer valid because the fleet is confirmed UP. This is what keeps
    ``hscc autodown status`` honest: after a successful wake, ``state: up`` and
    ``down since`` can never coexist (the §8 self-describing-reality rule).
    """
    cfg = load_config()
    cfg["state"] = "up"
    cfg["wake_source"] = None
    cfg["wake_at"] = None
    cfg["wake_trigger_text"] = None   # no longer needed once the wake is done
    cfg["down_since"] = None
    cfg["reason"] = ""
    save_config(cfg)


def autoup(serving_path=None, run_cmd_fn=None, http_check_fn=None,
           clock=None, sleep_fn=None, wake_grace_minutes=None, now=None,
           notify=True, lock_now=None, pauses_directory=None):
    """Bring the serving layer back up (§4/§4.5/§5), under the autodown lock.

    Entry point wraps the real sequence in the autodown O_EXCL lockfile so
    autoup is mutually exclusive with teardown (a wake must never race an
    in-flight teardown) and with a second autoup (§8 double-teardown). The
    lock is released on EVERY exit path so it can never leak and wedge the
    daemon.

    Two gates run before any start is issued:
      * ``state == "up"`` ⇒ the layer is already up — re-issuing starts would
        be pointless. Return ``busy``.
      * another teardown/autoup holds the lock ⇒ ``busy``.

    Idempotent: if ``autodown.json.state`` is already ``waking`` we return an
    ``already-waking`` result WITHOUT starting anything, so two wake triggers
    can never start two parallel wakes.

    The sequence itself (inside the lock) is per §4/§4.5/§5, and each step is
    logged via daemon_ops.log:

      1. Mark ``state: "waking"`` (idempotent guard on entry).
      1a. Build the wake plan. An EMPTY plan means we cannot determine what
          to start (serving.json missing/corrupt ⇒ ``load_serving`` returned
          None). This is a FAILURE, not a success: do NOT claim ``up`` when
          zero units were started/confirmed (§8, audit F7) — record it loudly
          (``critical`` notify + honest ``state: "error"``) and clear the block
          so the layer is never left down AND unsupervised (the v1.9.0 residual;
          the ``state`` is ``"error"``, NOT ``"down"``, because cycle()'s
          self-heal would re-latch a ``"down"`` and undo exactly that).
      1b. End the durable ``deliberate_down`` stay-down on that failure too
          (t_9c437f03) — same sanctioned popper as step 2a, with the EMPTY
          plan. A wake has been requested, which IS the escape hatch from a
          stay-down, so the teardown's order is revoked even though this wake
          starts nothing; leaving it stamped would re-suppress supervision
          (``check_workers`` / ``check_proxy`` / the trigger notify gate)
          through the door step 1a's block clear just opened. Cannot arm a
          relaunch: post_boot gate 2 needs NON-EMPTY ``units``. Fail-soft.
      1c. EVERY unit parked ⇒ ``all-paused``, a wake that changes NOTHING
          (t_af9901e2). The ``node_pauses`` overlay holds every node the plan
          needs, so there is no unit this wake may start. NOT the empty-plan
          failure (§1a) — ``serving.json`` is fine and the plan is full, it just
          has no startable member, so reporting ``no-units`` ("we cannot tell what
          to start") would blame a file that is not broken; and NOT ``up``,
          because claiming up with zero units started is precisely the §8 / audit
          F7 false success. It restores the ``state`` step 1 overwrote and writes
          nothing else — no ``wake_source``/``wake_at``, no ``post_boot`` marker,
          no block clear — because each of those records either ARMS a launch
          (the post-boot footprint) or STANDS SUPERVISION DOWN (the stay-down the
          block and marker carry), and a wake that started nothing has earned no
          claim on either. The pre-wake posture — down, blocked, watchdog holding
          — is the posture a fully parked fleet wants, and clearing the stay-down
          there is what would let another repair path walk the parked nodes back.
      2. Record ``wake_source`` + ``wake_at``.
      2a. Re-arm the post-boot ``expected_up`` marker (t_576964d5, moved up by
          t_278b35b2) — BEFORE any start is issued, so a wake that later times
          out still ends the durable ``deliberate_down`` stay-down instead of
          pinning the fleet down forever. Fail-soft, like ``cmd_cluster_up``'s
          own pre-launch record.
      3. Start the serving layer back up — EVERY unit in serving.json:
         orchestrator FIRST (§4.3), then workers. The wake plan comes from the
         shared ``serving.fleet_up_plan()`` — the same source of truth
         ``hscc cluster up`` uses — so the full set that went DOWN (orchestrator
         AND keepalive AND non-keepalive workers) comes back UP. Keepalive
         units are NO LONGER exempt on the way up: fleet-up restores the whole
         layer.
         ONE exemption, and it is the operator's: a unit whose span contains a
         node the ``node_pauses`` overlay holds is SKIPPED (t_af9901e2) — a
         parked node is not resurrected by ``--ensure``, and the readiness wait
         below never waits for it. See the NODE-PAUSE SKIP SEAM note above
         ``_parked_nodes`` for why the whole span goes and why only starts skip.
         A wake that starts nothing because EVERY unit is parked reports
         ``all-paused`` and changes no state at all (see step 1c).
      4. Wait for readiness — poll each unit's port until healthy or timeout
         (§4.4, ``VLLM_LOAD_GRACE_MINUTES`` window; injectable probe + clock).
      5. Clear the watchdog block ONLY after serving is confirmed up (§4.5):
         ``blocked: false``, remove ``intentional``, clear ``failures``. Order
         is critical — clearing before units are ready would let the first
         watchdog tick see a not-yet-ready cluster and latch the breaker.
      6. Set ``state: "up"``, clear ``wake`` bookkeeping AND ``down_since``.
      7. Notify operator (desktop; CPU-side).

    Failure handling (§8 wake-fails) — if a start fails OR readiness times out,
    do NOT silently leave ``state:"waking"`` forever with the block latched
    (an invisible wedge). We: record the failure, clear ``intentional`` so the
    watchdog resumes and can heal, notify loudly, and leave ``state: "up"``
    (the §8 ``up-or-error`` semantic: the layer is not confirmed down) with a
    clear ``reason`` an operator can act on.

    The empty-plan failure (§1a) follows the SAME principle: with NOTHING
    started, the layer is down and nothing supervises it if the block stays
    latched — the worst half-state (per §8, "favor UP and supervised over
    down and unsupervised"). It clears ``intentional`` too, letting the
    watchdog resume and heal whatever is actually there, and records an
    honest ``state: "error"`` (NOT ``"up"`` — nothing was started) with the
    reason. It also ENDS the ``deliberate_down`` stay-down (§1b), because the
    block-clear alone does not achieve that principle: a stamp there stands
    ``check_workers`` / ``check_proxy`` / the notify gate down through the very
    door the clear just opened.

    Returns a result dict with ``result`` in
    (``up`` | ``busy`` | ``already-waking`` | ``start-failed`` | ``not-ready`` |
    ``no-units`` | ``all-paused``) plus ``started`` (the units issued start),
    ``ready`` (the units confirmed healthy) and ``paused`` (the unit ids SKIPPED
    because a node of their span is held by ``node_pauses``).

    All external side-effects are injectable, so running this NEVER touches the
    live cluster. ``pauses_directory=`` is the ``node_pauses`` explicit-root seam
    (a temp overlay dir in tests, HOME's ``~/.hscc`` in production) — like every
    other parameter here it exists so the wake can be exercised without a fleet.
    """
    if not _acquire_lock(now=lock_now):
        log("Autodown autoup: autodown.lock held by another teardown/autoup "
            "— returning busy (no starts issued)")
        return {"result": "busy", "started": [], "ready": []}
    try:
        return _autoup_locked(serving_path=serving_path, run_cmd_fn=run_cmd_fn,
                              http_check_fn=http_check_fn, clock=clock,
                              sleep_fn=sleep_fn,
                              wake_grace_minutes=wake_grace_minutes, now=now,
                              notify=notify, pauses_directory=pauses_directory)
    finally:
        _release_lock()


def _autoup_locked(serving_path=None, run_cmd_fn=None, http_check_fn=None,
                   clock=None, sleep_fn=None, wake_grace_minutes=None, now=None,
                   notify=True, pauses_directory=None):
    """The wake sequence itself, run while holding the autodown lock.

    Split out of ``autoup()`` so the O_EXCL lock acquisition + release live in
    exactly two places (the wrapper's begin / ``finally``) and every gate and
    early-return here runs under the lock. All existing behavior (idempotent
    waking guard, start order, block-clear-after-ready, failure recovery) is
    unchanged; only the ``state=="up"`` gate and the empty-plan failure (§8)
    are new.
    """
    from . import serving as serving_mod

    run_cmd = run_cmd_fn or _util_run_cmd()
    http_check = http_check_fn or _util_http_check_probe()
    serving = serving_mod.load_serving(serving_path)
    ts = now or now_iso()

    # -- 0. State gate (§8 double-teardown) -------------------------------
    # If the layer is already recorded up, there is nothing to wake — re-issue
    # starts would be pointless. Check UNDER the lock so it is atomic with a
    # concurrent teardown (which also holds the lock to write its "down").
    cfg = load_config()
    # The state step 1 overwrites and step 1c may have to put back (§1c).
    prior_state = cfg.get("state")
    if cfg.get("state") == "up":
        log("Autodown autoup: state is already \"up\" — returning busy "
            "(no starts issued)")
        return {"result": "busy", "started": [], "ready": [], "paused": []}

    # -- 1. Mark waking — idempotent guard --------------------------------
    if cfg.get("state") == "waking":
        # Another wake is already in flight. No-op: never start two parallel
        # wakes from one trigger set.
        log("Autodown autoup: already waking — no-op (wake in flight)")
        return {"result": "already-waking", "started": [], "ready": [],
                "paused": []}
    cfg["state"] = "waking"
    save_config(cfg)

    # Build the wake plan — the FULL fleet (all units incl. keepalive).
    plan_all = _build_wake_plan(serving)
    # -- 1-PAUSE. Node-pause skip seam (t_af9901e2) -----------------------
    # ``plan`` is what this wake may START; ``parked`` is what the operator has
    # promised to a park. Everything downstream — the post-boot footprint, the
    # start loop, the readiness wait, the reported wake set — runs on ``plan``,
    # so a parked unit is absent from every record that could later resurrect it.
    # ``plan_all`` survives only for the §1a emptiness test: an all-parked fleet
    # is not a corrupt serving.json.
    plan, parked = _partition_wake_plan(plan_all,
                                        pauses_directory=pauses_directory)
    paused_ids = [entry["unit_id"] for entry, _nodes in parked]

    # -- 1a. EMPTY plan ⇒ failure, not success (§8 / audit F7 / residual) --
    # An empty wake plan means we could not determine what to start
    # (serving.json missing/corrupt ⇒ load_serving returned None). Reporting
    # state:"up" while starting nothing would be a vacuous success (audit F7).
    # This is a FAILURE, and it must NOT leave the watchdog suppressed with
    # nothing running (the v1.9.0 residual): clearing ``intentional`` so
    # ordinary supervision resumes and the watchdog can heal whatever is
    # actually there, recording the failure loudly, and setting an HONEST
    # ``state: "error"`` — NOT ``"up"``, since zero units were started, and
    # NOT ``"down"``, which cycle()'s self-heal would immediately re-latch
    # and re-suppress the watchdog (undoing this fix). "error" means "the
    # layer is not up; autodown has released it to the watchdog".
    if not plan_all:
        # -- 1b. End the stay-down BEFORE releasing the watchdog (t_9c437f03) --
        # INTENTIONAL: an empty-plan wake CLEARS the durable ``deliberate_down``
        # stay-down, through the same sanctioned popper step 2a uses
        # (``post_boot.record_expected_up``) with the EMPTY plan. Read this as a
        # decision, not an oversight — the three alternatives were weighed:
        #   * leaving it set — rejected. Its meaning is "the fleet stays down
        #     until the next fleet-up" (post_boot D1/ESCAPE HATCH), and step 1a
        #     is reachable ONLY from ``autoup()``: by the time we are here a
        #     fleet-up has already been requested, so the order the record
        #     enforces has been revoked. Worse, it would cancel the one thing
        #     this failure path exists to do: clearing ``intentional`` just
        #     lines below is justified by "never leave the layer down AND
        #     unsupervised", yet a stamped stay-down re-suppresses supervision
        #     through the other door — ``health.check_workers`` and
        #     ``health.check_proxy`` stand down entirely on
        #     ``deliberately_down()``, and ``trigger`` stops notifying. One
        #     line releases supervision, the missing line pins it back: the same
        #     wedge class t_278b35b2 removed at step 2a, reached two statements
        #     earlier.
        #   * clearing with a NEW record shape (an "empty-plan" stand-down) —
        #     rejected. A new shape belongs to post_boot.py, and as framed it
        #     either keeps ``deliberately_down()`` truthy (that is "leave it
        #     set" wearing a nicer label) or does not (this branch, plus a
        #     breadcrumb the operator can already get: ``cleared_at`` survives
        #     here, and autodown.json carries ``state: "error"`` + this reason).
        # WHY CLEARING CANNOT ARM A RELAUNCH: launch authority needs NON-EMPTY
        # ``units`` (post_boot gate 2), and an empty plan writes ``units: []``,
        # so the post-boot pass stays inert. This releases SUPERVISION, never
        # LAUNCH. The resulting state — ``units: []`` and no ``deliberate_down``
        # — means "nothing is expected up and nobody holds a standing stay-down
        # order": the pass reports ``no-marker``, and every consumer supervises
        # exactly as it did before the record existed.
        # The marker ``reason`` names the empty plan for the human reading
        # ``~/.hscc/expected-up.json``; it is DISPLAY ONLY — no consumer may
        # branch on it (or on record presence alone), same rule as step 2a.
        # Fail-soft: a marker problem never blocks the failure path.
        try:
            from . import post_boot as _pb
            _pb.record_expected_up(
                plan, reason="autodown wake: empty plan (nothing to start)")
        except Exception as e:
            log(f"Autodown: post_boot stay-down clear failed ({e})", "WARN")
        # The block was latched intentional (as teardown left it); clear it so
        # the watchdog resumes supervision. State → "error" (honest: nothing
        # started), reason records the failure for status + operator action.
        _clear_intentional_block(
            reason="autodown: wake failed — empty wake plan; watchdog resuming")
        msg = ("autodown: wake FAILED — empty wake plan; cannot determine "
               "what to start (serving.json missing/corrupt?)")
        _record_wake_failure(msg, state="error")
        _notify(msg, "HSCC Autodown Wake Failed", priority="critical")
        log(msg, "ERROR")
        return {"result": "no-units", "started": [], "ready": [],
                "paused": paused_ids}

    # -- 1c. EVERY unit parked ⇒ a wake that changes NOTHING (§1c) --------
    # (t_af9901e2) The plan was FULL and ``node_pauses`` holds a node of every
    # unit in it, so this wake may start nothing. It is a no-op in the strict
    # sense: the ``state`` step 1 stamped is put back and no other record moves.
    # Not ``no-units`` (that means "serving.json will not tell us what to start"
    # and clears the stay-down + releases the watchdog — neither is true here),
    # not ``up`` (zero units started). The pre-wake posture is what a fully
    # parked fleet wants: down, block latched, watchdog holding.
    if plan_all and not plan:
        cfg["state"] = prior_state
        save_config(cfg)
        names = ", ".join(f"{entry['unit_id']}[{','.join(nodes)}]"
                          for entry, nodes in parked)
        log(f"Autodown autoup: every unit is parked by node_pauses — NO starts "
            f"issued, state restored to {prior_state!r}; skipped: {names}",
            "WARN")
        return {"result": "all-paused", "started": [], "ready": [],
                "paused": paused_ids}

    # -- 2. Record the wake trigger (§4.2) ---------------------------------
    cfg["wake_source"] = cfg.get("wake_source") or "cycle"
    cfg["wake_at"] = ts
    save_config(cfg)
    log("Autodown autoup: state=waking, wake recorded")

    # -- 2a. Re-arm the post-boot expected_up marker BEFORE launching -------
    # (t_576964d5; moved up from post-readiness by t_278b35b2.)
    # WHY PRE-LAUNCH: this record is what ends the durable ``deliberate_down``
    # stay-down (``record_expected_up`` pops it — post_boot D1). Recorded only
    # after a CONFIRMED wake, a wake that later times out returned early from
    # ``_handle_wake_timeout`` and never reached it, so the fleet stayed pinned
    # "deliberately down" forever and every stay-down consumer — the post-boot
    # pass, check_workers, check_proxy — stood down permanently: nothing could
    # ever heal again. Like ``cmd_cluster_up`` (hscc-cluster/hscc.py), the
    # marker says what the fleet SHOULD be running even if this wake's own
    # launches then fail, so it is written BEFORE the first unit starts and the
    # failure paths (the empty plan at 1b included, which records the EMPTY
    # footprint for exactly that reason) all inherit an already-cleared
    # stay-down.
    # WHY THIS IS SAFE FOR THE POST-BOOT PASS: gate 3 of post_boot's gate order
    # (``autodown.classify`` / ``intentional_window``) refuses to resurrect
    # anything while the block is latched or the state is ``waking``, and BOTH
    # hold here — the block is cleared only at step 5 (after readiness) and
    # state is ``waking`` since step 1 — and gate 6 additionally requires the
    # autodown lock this wake is holding. A fresh marker can therefore never
    # arm a relaunch mid-wake.
    # THE TWO STAY-DOWN WORDINGS (reviewer note on PR #243): the record being
    # popped here was stamped by one of TWO sanctioned paths —
    # ``clear_expected_up("hscc cluster down")`` (the operator) or
    # ``clear_expected_up("autodown: intentional idle teardown")`` (idle
    # teardown, autodown.py:5a). This wake lifts the stay-down for BOTH, and
    # for neither does it read or branch on ``reason``: a wake is a fleet-up,
    # and fleet-up is the sanctioned escape hatch from a stay-down (post_boot
    # module docstring). The ``reason`` discriminator belongs to the consumers
    # that READ ``deliberately_down()``; branching on it here would let an
    # operator-worded stay-down re-pin a fleet we are actively waking.
    # Fail-soft: a marker problem never breaks the wake.
    try:
        from . import post_boot as _pb
        _pb.record_expected_up(plan, reason="autodown wake")
    except Exception as e:
        log(f"Autodown: post_boot marker record failed ({e})", "WARN")

    # -- 3. Start the serving layer back up (orchestrator FIRST, §4.3) -----
    # The start subprocess (`sparkrun run --no-follow`) is NOT a quick status
    # call. On real hardware the launch phase alone takes 40s+ (the wake-fails
    # incident), before the model even begins loading — and run_cmd's default
    # timeout=30 is meant for quick status calls and would kill the start every
    # time. Size the subprocess timeout against the model-load grace window
    # (VLLM_LOAD_GRACE_MINUTES, default 20), the same knob the readiness poll
    # below uses — NOT wake_grace_minutes, which is the readiness-window
    # override only and may be 0 in tests without meaning \"kill the start\".
    # Readiness, not process exit, is the real success signal (step 4): a slow
    # launch that eventually becomes ready still wakes successfully.
    start_timeout = _wake_ready_grace_minutes() * 60
    started = []
    # A2 launch guard (HEAL_CASCADE 2026-10-14): a wake must not start a unit
    # onto a host whose GPU already holds a foreign vLLM — over-committing the
    # GPU is how a wake becomes the 2026-10-14 incident. One status fetch for
    # the whole plan; any refusal is routed through the §8 start-failure path
    # (record failure, clear intentional, notify) — never a silent skip.
    from . import health as _health  # deferred: avoids an import cycle
    from .launch_guard import declared_footprint as lg_declared_footprint
    guard_status = _health._launch_guard_status_fn()
    guard_declared = lg_declared_footprint(serving)
    # Parked units are announced BEFORE anything starts, so a reader of the
    # daemon log sees the skip on its own line instead of buried between starts
    # (and can tell "skipped, as parked" from "started, then refused").
    for entry, blocked in parked:
        log(f"Autodown autoup: SKIPPING {entry['kind']} unit "
            f"{entry['unit_id']} — node_pauses holds "
            f"{', '.join(blocked)} (a parked node is not resurrected by "
            f"--ensure)")
    for entry in plan:
        refused_host = None
        for host in entry["nodes"]:
            if not _health._guard_launch_or_refuse(
                    host, entry["port"], entry["nodes"],
                    "autoup", entry["unit_id"], status=guard_status,
                    declared=guard_declared):
                refused_host = host
                break
        if refused_host is not None:
            return _handle_start_failure(
                entry, {"ok": False, "output": (
                    f"launch guard refused start on {refused_host}: a vLLM "
                    "outside the declared span is already there (or host "
                    "status unavailable) — see daemon log")},
                notify=notify, paused=paused_ids)
        res = run_cmd(entry["cmd"], timeout=start_timeout)
        started.append({"kind": entry["kind"], "nodes": entry["nodes"],
                        "port": entry["port"], "cmd": entry["cmd"],
                        "ok": bool(res.get("ok"))})
        if not res.get("ok"):
            return _handle_start_failure(entry, res, notify=notify,
                                         paused=paused_ids)
        log(f"Autodown autoup: started {entry['kind']} unit {entry['unit_id']}")

    # -- 4. Wait for readiness (§4.4) ---------------------------------------
    ready, ok = _wait_ready(plan, http_check_fn=http_check, clock=clock,
                            timeout_seconds=(
                                wake_grace_minutes * 60
                                if wake_grace_minutes is not None else None),
                            sleep_fn=sleep_fn)
    if not ok:
        msg = ("autodown: wake READINESS TIMEOUT after "
               f"{_wake_ready_grace_minutes()}m — units not all healthy")
        return _handle_wake_timeout(plan, ready, msg, notify=notify,
                                    paused=paused_ids)

    # -- 5. Clear the watchdog block ONLY after serving confirmed up (§4.5) -
    # Order is critical: clearing before units are ready would let the very
    # first watchdog tick see a not-yet-ready cluster and latch the breaker.
    # By construction we are here only after _all units_ answered healthy.
    _clear_intentional_block(reason="serving layer up (autodown wake complete)")
    log("Autodown autoup: watchdog block cleared after readiness confirmed")

    # -- 6. Set state up + clear wake bookkeeping AND down_since (§4.6) ------
    _record_wake_success()

    # NOTE: the post-boot expected_up marker was already re-armed at step 2a,
    # BEFORE the launch phase — one record per wake, not two (t_278b35b2).

    # -- 7. Notify operator (§4.7) ------------------------------------------
    if notify:
        # Desktop-only notice. Harmony-quiet by default.
        _notify("HSCC serving layer is back UP (idle autodown wake complete)",
                "HSCC Autodown — Serving Up", priority="normal")
    return {"result": "up", "started": started,
            "ready": [e["unit_id"] for e in plan],
            "paused": paused_ids}


def _util_run_cmd():
    """Deferred import of util.run_cmd (avoids import churn at module top)."""
    from .util import run_cmd
    return run_cmd


def _handle_start_failure(entry, res, notify=True, paused=None):
    """Wake-fails path when a ``sparkrun run`` returns non-ok (§8).

    Do NOT leave ``state:\"waking\"`` forever with the block latched. Clear the
    ``intentional`` marker so the watchdog resumes and can heal, record the
    failure, notify loudly, and leave ``state: \"up\"`` (not confirmed down) with
    a reason an operator can act on. ``wake_source``/``wake_at`` are kept so the
    operator can see the trigger.
    """
    out = _cmd_error_text(res)
    msg = (f"autodown: wake FAILED starting {entry['kind']} unit "
           f"{entry['unit_id']}: {out}")
    # Clear intentional so the watchdog resumes supervision + can heal.
    _clear_intentional_block(reason="autodown: wake failed — watchdog resuming")
    _record_wake_failure(msg)
    log("Autodown autoup FAILED at " + f"{entry['kind']} unit "
        f"{entry['unit_id']} ({out}); state=up, intentional cleared", "ERROR")
    if notify:
        _notify(f"HSCC autodown: wake FAILED starting {entry['kind']} unit "
                f"{entry['unit_id']} — serving layer NOT up, watchdog resuming",
                "HSCC Autodown Wake Failed", priority="critical")
    return {"result": "start-failed", "failed_at": entry["unit_id"],
            "started": [], "ready": [], "paused": list(paused or [])}


def _handle_wake_timeout(plan, ready, msg, notify=True, paused=None):
    """Wake-fails path when readiness times out (§8).

    Same principle: do NOT leave ``state:\"waking\"`` forever with the block
    latched (invisible wedge). Clear ``intentional`` so the watchdog resumes and
    can heal whatever failed to come up, record the failure, notify loudly, and
    leave ``state: \"up\"`` with a reason. ``wake_source``/``wake_at`` kept so the
    operator can see the trigger.
    """
    _clear_intentional_block(reason="autodown: wake readiness timeout — "
                                    "watchdog resuming")
    _record_wake_failure(msg)
    log(f"Autodown autoup READINESS TIMEOUT; state=up, intentional cleared "
        f"(ready={ready})", "ERROR")
    if notify:
        _notify("HSCC autodown: wake READINESS TIMEOUT — serving NOT confirmed "
                "up; watchdog resuming to heal",
                "HSCC Autodown Wake Timeout", priority="critical")
    return {"result": "not-ready", "ready": ready, "plan": plan,
            "paused": list(paused or [])}


# ---------------------------------------------------------------------------
# Phase 6 — activity-source probes into record_activity (§1d)
# ---------------------------------------------------------------------------
#
# Each probe detects one of the §1d activity sources and, when it fires, calls
# ``record_activity(source)`` — the single choke point that advances
# ``last_activity_iso`` on disk (resetting the idle window). cycle() runs all
# three every tick (autodown.py:399-421), each wrapped in try/except so a
# broken probe can never break the cycle. All probes are fail-safe: missing /
# unreadable signals never fabricate activity.

# §1d.1 — the HSCC API server writes an authenticated-request timestamp here
# (hscc-api/api_server.py::_do_stamp_http_activity). This lives at
# ~/.hscc/activity.json — OUTSIDE ~/.hscc/state/ — deliberately: activity is
# event-driven (updated only on a request), not a periodic stream, so it must
# not sit in the daemon-streams dir that verify.py::check_daemon_streams
# treats as requiring fresh ok:true entries. state/ means exactly "periodic
# streams the daemon refreshes". Override in tests.
HTTP_ACTIVITY_STATE = os.path.expanduser("~/.hscc/activity.json")


def _read_activity_ts(activity_file=None):
    """Best-effort parse of the API activity file's ``timestamp`` (§1d.1).

    Returns an aware datetime, or None if the file is missing/unreadable/not a
    dict/no timestamp. Never raises.
    """
    path = activity_file or HTTP_ACTIVITY_STATE
    try:
        with open(path) as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    if not isinstance(data, dict):
        return None
    ts = data.get("timestamp")
    return _parse_iso(ts) if ts else None


def probe_http_activity(activity_file=None):
    """Stamp ``record_activity(\"http\")`` when the API server logged a request
    newer than our last activity (§1d.1).

    Called each cycle. Compares the API state file's ``timestamp`` (written on
    every AUTHENTICATED request) against the config's ``last_activity_iso``;
    stamps only when the API activity is NEWER than what we last recorded, so a
    steady stream of requests keeps the window rolling without redundant writes.

    Returns True if it stamped. Fail-safe: no file / unparseable timestamp ⇒
    do NOT stamp (never fabricate API activity from an unreadable signal).
    """
    ts = _read_activity_ts(activity_file)
    if ts is None:
        return False
    cfg = load_config()
    last = _parse_iso(cfg.get("last_activity_iso"))
    if last is not None and ts <= last:
        return False   # no NEW API activity since we last recorded
    record_activity("http")
    return True


def probe_kanban_activity(kanban_db=None):
    """Stamp ``record_activity(\"kanban\")`` when the board has live/imminent
    work (§1d.3: \"new kanban card / task is activity\").

    The fleet drives work through the kanban DB; a board with any
    running/ready/review/qa/... card is the operator working. We stamp whenever
    the board has live/imminent work, which resets the idle timer while a
    pipeline is in flight — an active board keeps the cluster awake, and a card
    that arrives while DOWN is detected by the wake seam (a fresh last_activity
    beats down_since) and triggers autoup.

    Counting activity only when there IS work (vs. a transition detector)
    is intentional and safe: the idle interlock §6.1 already blocks teardown
    while work is active, so the probe's only real effect is keeping the
    window rolled while work runs and firing the wake seam on a new card.

    NOTE the failure semantics differ from ``_has_active_work`` (the teardown
    predicate, which returns True on an unreadable DB — conservative for
    teardown). For an ACTIVITY signal that polarity is backwards: stamping on an
    unreadable DB would fabricate perpetual activity from a dead board. So we
    only stamp when a board is POSITIVELY readable AND has active work; an
    unreadable board is skipped (no stamp from it), and False means "no board
    I could read holds work" — the same reading as ``list_stale_tasks``.

    t_94950026 (off Hermes internals): this was the last read in this module
    that opened a board itself — ``connect_closing()`` with no ``board=``, i.e.
    the write-capable door on the default board only. Two contracts it broke,
    both already held everywhere else here:
      * ONE enumeration. ``_enum_board_names`` is the single board seam (§1a);
        a probe that skipped it saw only ``default``, so live work on a project
        board never rolled the idle window and never fired the wake seam.
      * The read-only door. A SELECT must not need ``connect_closing()``'s
        writability preflight, which imports ``hermes_state`` — a module the
        brew libexec venv does not ship (see ``board_pin.open_board_ro`` and
        t_a594ce03). Reads of a named board go through ``board_pin`` so an env
        pin can never answer for a different board (t_b014c2b8).
    """
    if kanban_db is None:
        kb = _load_kanban_db_or_default()
        if kb is None:
            return False   # can't read the board ⇒ can't verify activity
        kanban_db = kb
    try:
        boards, multi = _enum_board_names(kanban_db)
    except Exception:
        # Cannot even enumerate ⇒ nothing verifiable to stamp on.
        return False
    for board in boards:
        try:
            with board_pin.open_board_ro(kanban_db, board, multi=multi) as conn:
                row = _probe_active(conn)
        except Exception:
            # Unreadable board — no signal from it; keep scanning the rest.
            continue
        if row is not None:
            record_activity("kanban")
            return True
    return False


def probe_prci_activity(prci_checker=None):
    """Stamp ``record_activity(\"prci\")`` when a tracked repo has an open
    PR or running CI (§1d.4: \"PR/CI activity\"). Returns True if it stamped.

    Mirrors ``probe_kanban_activity``: open PRs / active CI runs are live fleet
    work, so their presence rolls the idle window (keeps the cluster awake
    through a review/merge or build cycle) and, while DOWN, fires the wake seam
    (a fresh ``last_activity_iso`` beats ``down_since`` and triggers autoup).

    ACTIVITY polarity is opposite the teardown fail-safe — same rule as
    ``probe_kanban_activity``: we stamp ONLY on POSITIVELY confirmed activity.
    An unreachable / raising checker returns False (no stamp); fabricating
    perpetual activity from an unverifiable source is worse than not stamping,
    and the teardown interlock ``_has_active_pr_ci`` independently fails safe
    to active on that same unreachable signal (§1a). ``prci_checker`` is the
    same injectable zero-arg checker as ``_has_active_pr_ci`` (tests pass a
    fake so they never hit a real repo/network).
    """
    if prci_checker is None:
        prci_checker = _screen_prci
    try:
        result = prci_checker()
    except Exception:
        # Unverifiable source ⇒ cannot positively confirm activity ⇒ no stamp.
        return False
    if result is _PRCI_UNREACHABLE:
        return False   # cannot verify ⇒ do not fabricate activity
    if isinstance(result, dict) and (
            result.get("open_prs") or result.get("active_runs")):
        record_activity("prci")
        return True
    return False


def _default_probes(kanban_db=None):
    """Build the default cycle() probe closures (§1d).

    probe_kanban_activity needs the injectable kanban_db (tests pass a fake);
    the others read module-level paths. Each closure takes NO args and returns
    True if it stamped, so cycle() can run them uniformly.
    """
    return [
        lambda: probe_http_activity(),
        lambda: probe_kanban_activity(kanban_db),
        lambda: probe_prci_activity(),
    ]


# ---------------------------------------------------------------------------
# Phase 8 — daemon-start recovery + self-healing intentional block
#           (§8 "daemon dies while down" / "while waking" /
#            "watchdog-block file corrupt/missing")
# ---------------------------------------------------------------------------


def _assert_intentional_block():
    """(Re)write the watchdog block as an intentional autodown (§8/§3.2).

    Loads the current block, sets ``blocked: true`` + ``intentional:
    \"autodown\"`` with the teardown reason and a fresh ``blocked_at``, and
    persists it — so the (new) daemon's watchdog backs off instead of
    resurrecting an intentionally-down serving layer (C2). Idempotent:
    re-asserting an already-correct block is a harmless rewrite. Never raises
    (load/save are self-contained).
    """
    from . import lifecycle
    block = lifecycle.load_watchdog_block()
    block["blocked"] = True
    block["intentional"] = "autodown"
    block["reason"] = WATCHDOG_TEARDOWN_REASON
    block["blocked_at"] = now_iso()
    lifecycle.save_watchdog_block(block)
    return block


def _self_heal_intentional_block():
    """Re-assert the intentional block only when it is missing/corrupt (§8).

    Called EVERY cycle while ``state == \"down\"``. Returns True when it rewrote
    the block (it was deleted, corrupt, or reset — ``intentional != \"autodown\"``
    OR ``blocked`` is False), False when the block was already correctly asserted
    (``blocked: true`` AND ``intentional: \"autodown\"``). This self-healing means
    a lost OR half-cleared block file can never let the watchdog resurrect a
    deliberately-down layer.

    The ``blocked`` clause is the defense-in-depth for FINDING 2 (§8 forbids the
    silent half-state): the watchdog's backoff-elapsed path historically popped
    ``blocked_at``/``reason`` but NOT ``intentional``, leaving a ``blocked: False
    + intentional: "autodown"`` block. A block with ``blocked`` False but
    ``intentional == "autodown"`` is NOT already-asserted — it is a split-brain
    wedge that would let the next watchdog tick resurrect the orchestrator. Treat
    it as needing re-assert.
    """
    from . import lifecycle
    block = lifecycle.load_watchdog_block()
    if block.get("intentional") == "autodown" and block.get("blocked"):
        return False  # already correctly asserted — leave it untouched
    _assert_intentional_block()
    return True


def resume_from_restart():
    """Recover autodown state ONCE on daemon startup (§8).

    Read ``~/.hscc/autodown.json`` and reconcile reality with the new
    daemon's supervision. Never touch the serving layer when disarmed.

    - ``enabled == false`` ⇒ do nothing at all (C5 — never act when disarmed).
    - ``state == \"down\"`` ⇒ the layer is intentionally down but NOTHING
      supervises it after a daemon restart. Re-assert the watchdog block
      (``blocked: true, intentional: \"autodown\"``) so the new daemon's
      watchdog doesn't resurrect it, and resume monitoring (the normal cycle
      loop takes over). The serving layer STAYS down — that was the operator's
      intent; wake still works on the next event.
    - ``state == \"waking\"`` ⇒ a wake may or may not have finished. Clear the
      stale ``\"waking\"`` (it would trip ``autoup``'s already-waking guard) and
      RE-RUN autoup — idempotent (``--ensure`` on already-running units is a
      no-op) — to finish the wake. SAFE = finish the wake.
    - ``state == \"up\"`` / ``error`` / unknown ⇒ reconcile the contradiction
      path: if the watchdog block is still latched with
      ``intentional == \"autodown\"``, it is stale (autodown is not claiming
      the layer is down/waking) — clear it so supervision resumes. ``error``
      already had its block cleared by autoup's failure handling, so this is
      normally a no-op there (do NOT re-latch — the watchdog owns supervision).

    Fully defensive: if anything here raises, callers that need to guarantee
    the daemon boots use ``resume_from_restart_defensive()`` — a broken
    autodown must never stop the daemon starting (§8 guiding principle).
    """
    cfg = load_config()
    if not cfg.get("enabled"):
        # Disarmed — do nothing at all. Never re-assert the block, never wake.
        return
    state = cfg.get("state")
    if state == "down":
        _assert_intentional_block()
        log("Autodown startup: state=down → watchdog block re-asserted "
            "(intentional autodown); monitoring resumed, serving stays down")
    elif state == "waking":
        # A wake may or may not have finished after the daemon died. Clear the
        # stale ``waking`` (riding on the dead daemon's in-flight wake) so
        # autoup's already-waking guard doesn't no-op it, then re-run autoup
        # to finish the wake. ``--ensure`` makes re-running idempotent.
        cfg = load_config()
        cfg["state"] = "up"
        save_config(cfg)
        autoup()
        log("Autodown startup: state=waking → autoup re-run to finish the wake")
    else:
        # state == "up" / "error" / unknown: reconcile the contradiction path.
        # The reproduced mirror wedge is exactly this: an interrupted wake left
        # ``state: up`` with the watchdog block still latched intentional.
        # A restart must NOT leave the watchdog suppressed by that stale marker
        # — clear it so supervision resumes. For "error" the intentional block
        # was already cleared by autoup's failure handling, so this is normally
        # a no-op; if it somehow survived latched, clear it too (never re-assert,
        # never autoup — the watchdog owns supervision).
        try:
            _reconcile_stale_intentional_block()
        except Exception as e:
            log(f"Autodown startup stale-block reconcile error: {e}", "ERROR")


def resume_from_restart_defensive():
    """Startup hook for daemon_ops.run_daemon_loop — never blocks the boot (§8).

    Wraps ``resume_from_restart`` so ANY exception is logged and swallowed: the
    daemon must start even if autodown is broken. This is the ONLY function
    ``daemon_ops.run_daemon_loop`` calls at startup.
    """
    try:
        resume_from_restart()
    except Exception as e:
        log(f"Autodown resume_from_restart error — daemon starting anyway: {e}",
            "ERROR")

