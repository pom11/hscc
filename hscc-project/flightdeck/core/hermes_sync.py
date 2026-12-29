"""hermes_sync.py — NESTED 12: repo entries to the shared Hermes store.

Design ``docs/design/2026-12-24-nested-projects.md``, part 6 ("Hermes
projects"): ``hscc project sync-hermes`` writes registry (repo) entries to
the shared ``projects.db`` — folder plus attached orchestrator profile —
and NOTHING else.

The laws, in the order the code enforces them:

* **Repo entries only.** The registry is the entry list; tree.yaml
  umbrella/effort nodes are never written here.
* **Attached orch, named after the project.** Hermes projects are visible
  per-profile (``project_agents``), so a project's orchestrator profile
  ``<name>-orch`` is its natural owner. An orch profile that does not
  exist is a NAMED skip (rc 0) — a store project with no visible agent is
  a ghost nobody can open.
* **Match by PRIMARY folder, never take over.** A project already owning
  the repo's primary path is only ever ADDED TO (the missing orch agent).
  Its name, folders, primary, board and archived state keep their values;
  the store's rename/archive/delete/re-primary surfaces are never called.
  Matching walks the entry's own orch view first, then the host ``default``
  view — the two views the store's public reads expose for an entry.
* **Board-link stays OFF.** ``board_slug`` is never passed and never
  cleared: a bound board turns scratch cards into worktrees under
  ``<repo>/.worktrees/``, a path that bypasses the configured
  out-of-tree root (the RISK note). It waits for a test that proves the
  root is honoured.
* **Sync twice = zero writes.** Second run meets only ``unchanged`` rows.
* **A fault is a fault.** Any store error propagates out of :func:`sync`
  — never dressed as a per-entry clean no-op. The command turns it into
  rc 1 on stderr.

The store is reached through ``hermes_cli.projects_db`` public functions
ONLY (lazy import, the ``kanban._load_kanban_db`` pattern: stubbable in
tests, import-failure reported clearly). Never raw sqlite, never a
hand-opened projects.db — projects.db is Hermes' state, and hermes owns it.
"""

from __future__ import annotations

import os
import sys
from typing import Any, Iterable, Optional

# The host's conventional user-visible profile; the store scopes every
# public read by an attaching profile, so this is the second view we match
# through (after the entry's own orch).
DEFAULT_PROFILE = "default"

_HERMES_AGENT_PATH = "~/.hermes/hermes-agent"


class HermesSyncError(Exception):
    """Hermes' projects library could not be loaded at all (not installed).

    A store fault (sqlite/ValueError raised by the library's own calls) is
    NOT this error — it propagates untouched, per the fault law.
    """


def _load_projects_db() -> Any:
    """Import Hermes' shared projects library (lazy; stub-seam for tests)."""
    hermes_path = os.path.expanduser(
        os.environ.get("HERMES_AGENT_PATH", _HERMES_AGENT_PATH)
    )
    if not os.path.isdir(hermes_path):
        raise HermesSyncError(
            f"Hermes agent source not found at {hermes_path!r}; cannot reach "
            f"the shared projects store. Set HERMES_AGENT_PATH if it lives elsewhere."
        )
    if hermes_path not in sys.path:
        sys.path.insert(0, hermes_path)
    try:
        from hermes_cli import projects_db  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - defensive
        raise HermesSyncError(
            f"could not import hermes_cli.projects_db from {hermes_path!r}: {exc}"
        ) from exc
    return projects_db


def _load_profiles() -> Any:
    """Import Hermes' profiles module (same lazy pattern; existence checks)."""
    hermes_path = os.path.expanduser(
        os.environ.get("HERMES_AGENT_PATH", _HERMES_AGENT_PATH)
    )
    if not os.path.isdir(hermes_path):
        raise HermesSyncError(
            f"Hermes agent source not found at {hermes_path!r}; cannot check "
            f"orchestrator profiles. Set HERMES_AGENT_PATH if it lives elsewhere."
        )
    if hermes_path not in sys.path:
        sys.path.insert(0, hermes_path)
    try:
        from hermes_cli import profiles  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - defensive
        raise HermesSyncError(
            f"could not import hermes_cli.profiles from {hermes_path!r}: {exc}"
        ) from exc
    return profiles


def _row(project: str, repo: str, orch: str, status: str, *, reason: str = "",
         hermes: Optional[str] = None, board: Optional[str] = None) -> dict:
    return {"project": project, "repo": repo, "orch": orch, "status": status,
            "reason": reason, "hermes": hermes, "board": board}


def sync(projects: Iterable[Any], *, projects_db: Any = None,
         profiles: Any = None, db: Any = None,
         db_path: Optional[str] = None) -> dict:
    """One pass of the registry into the shared Hermes store.

    ``projects`` are :class:`flightdeck.core.registry.Project` entries (in
    registry order — never re-sorted). Returns the renderable document
    ``{"rows": [...], "counts": {status: n}}``. Every write is one of
    exactly two sanctioned calls: ``create_project`` (new entry, no board)
    or ``set_project_agents`` (matched project, merged agent set).
    """
    if projects_db is None:
        projects_db = _load_projects_db()
    if profiles is None:
        profiles = _load_profiles()
    owns_db = db is None
    if owns_db:
        db = projects_db.connect(db_path=db_path) if db_path else projects_db.connect()

    rows: list[dict] = []
    try:
        for entry in projects:
            rows.append(_sync_one(projects_db, profiles, db, entry))
    finally:
        if owns_db:
            try:
                db.close()
            except Exception:  # pragma: no cover - close is best-effort
                pass

    counts = {s: 0 for s in ("created", "attached", "unchanged", "skipped", "left")}
    for row in rows:
        counts[row["status"]] += 1
    return {"rows": rows, "counts": counts}


def _sync_one(projects_db: Any, profiles: Any, db: Any, entry: Any) -> dict:
    name = entry.name
    repo = entry.repo
    orch = f"{name}-orch"

    # 1 — the attached orchestrator must be a real profile, or nothing can
    # ever see the project we would create. Named skip, never a silent drop.
    if not profiles.profile_exists(orch):
        return _row(name, repo, orch, "skipped",
                    reason=f"no orchestrator profile {orch!r} — create it first "
                           f"(hscc-roles) or skip this entry")

    # 2 — match by primary folder, orch view first, then the host default view.
    match, view = None, None
    for v in (orch, DEFAULT_PROFILE):
        match = projects_db.find_by_primary_path(
            db, repo, include_archived=True, profile=v)
        if match is not None:
            view = v
            break
    if match is not None:
        label = getattr(match, "slug", None) or getattr(match, "id", None)
        if getattr(match, "archived", False):
            # A foreign archived match is left EXACTLY as it is: no restore,
            # no write — and no duplicate is created behind it.
            return _row(name, repo, orch, "left",
                        reason=f"project {label!r} owns this folder and is archived — "
                               f"restore it yourself if this folder is back in service",
                        hermes=label, board=getattr(match, "board_slug", None))
        agents = list(getattr(match, "agents", []) or [])
        if orch in agents:
            return _row(name, repo, orch, "unchanged", hermes=label,
                        board=getattr(match, "board_slug", None))
        # The ONE allowed mutation: add the missing agent, keep everything
        # else. set_project_agents replaces the set, so merge first — never
        # pass a set that drops anyone.
        merged = sorted(set(agents) | {orch})
        projects_db.set_project_agents(db, match.id, merged, profile=view)
        return _row(name, repo, orch, "attached",
                    reason=f"added {orch} to existing project {label!r}",
                    hermes=label, board=getattr(match, "board_slug", None))

    # 3 — new project: folders + orch ONLY. board_slug is never passed.
    pid = projects_db.create_project(
        db, name=name, folders=[repo], primary_path=repo,
        agents=[orch], profile=orch,
    )
    return _row(name, repo, orch, "created", hermes=pid, board=None)
