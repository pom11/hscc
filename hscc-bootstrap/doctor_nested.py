"""Nested-project doctor rows (NESTED 13, t_7aa1591d).

Design ``docs/design/2026-12-24-nested-projects.md``, Upgrading section:
"the lock says whether it is real — ``doctor``, ``project tree`` and
``project status`` say 'one-writer lock NOT active' with the fix. It is
never implied." These are the doctor halves of that sentence, plus the two
facts a half-done upgrade turns on:

* ``nested tree health`` — is tree.yaml loadable and on a supported
  version? A broken file is REPORTED, never rewritten (core/tree.py law);
  no file is a clean "not opted in yet", never a finding.
* ``one-writer lock`` — is the 0021 dispatch-gate carrier patch actually in
  the Hermes checkout's history (the same derivation
  ``apply_patches``/``doctor_hermes_runtime`` use)? Nothing here claims the
  lock is ACTIVE beyond patch presence — the hook only loads when the
  gateway restarts, and the detail says so.
* ``nested sync drift`` — every registry entry, is it present in the shared
  Hermes store with its orchestrator attached? "Nothing changes until they
  opt in": the row names exactly what a ``hscc project sync-hermes`` run
  would change, and a green row means that run would write nothing.

All three are WARN-only (fatal=False): doctor is bootstrap's Stage-1 gate,
and the design's half-done-upgrade law forbids nested drift from
hard-stopping an install.

Fence: the default targets are the operator's ``~/.flightdeck`` files, the
live Hermes checkout and the shared ``projects.db``, so every check REFUSES
inside a pytest process (or a process a pytest process spawned —
``doctor_rows.under_pytest``) unless its loader is injected.

Wiring posture follows doctor_hermes_runtime.py (t_ca46414d): one feature
module, one :func:`doctor_check` dispatch keyed on doctor.py's own
CHECK_NAME constants, three registry rows. ``projects.db`` is reached ONLY
through ``flightdeck.core.hermes_sync``'s lazy public-function loaders —
never raw sqlite, never a hand-opened database.
"""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path
from typing import Callable, Optional

import doctor_rows

CHECK_NAME_TREE = "nested tree health (tree.yaml)"
CHECK_NAME_LOCK = ("one-writer lock (0021 dispatch gate in the Hermes "
                   "checkout)")
CHECK_NAME_SYNC = ("nested sync drift (registry entries vs the Hermes "
                   "projects store)")

#: The carrier patch whose presence the lock row reads, matched by FILENAME
#: prefix so a subject reword upstream cannot silently retire the row.
LOCK_PATCH_PREFIX = "0021-"


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _default_home() -> Path:
    """The Hermes home — HERMES_HOME, else ``~/.hermes``. One derivation,
    same rule as doctor_hermes_runtime._default_home."""
    return Path(os.path.expanduser(
        os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")))


def _refused(name: str, seam: str, how: str) -> dict:
    """The shared in-suite ERROR: names the seam, never a silent pass."""
    return {"name": name, "ok": False, "fatal": False,
            "detail": f"{name.split(' (')[0]} refused inside a pytest process "
                      f"— inject {seam}",
            "fix": f"Pass {how}."}


def _load_flightdeck() -> types.SimpleNamespace:
    """``flightdeck.core.{registry,tree}`` from the sibling hscc-project
    package (the repo's own tree, same sibling walk doctor.py's other loaders
    use for hscc-roles). Import failure is a caller-visible fault — a row
    must not read as clean when its subject is unreachable."""
    proj = str(_repo_root() / "hscc-project")
    if proj not in sys.path:
        sys.path.insert(0, proj)
    from flightdeck.core import registry, tree  # noqa: PLC0415
    return types.SimpleNamespace(registry=registry, tree=tree)


# ---------------------------------------------------------------------------
# 1. tree health
# ---------------------------------------------------------------------------

def check_tree_health(name: str = CHECK_NAME_TREE, *, registry_path=None,
                      tree_path=None,
                      _load_flightdeck: Optional[Callable] = None) -> dict:
    """Is tree.yaml loadable? Missing = not opted in (clean); broken = a
    finding with the parse error verbatim and never a rewrite."""
    load = _load_flightdeck
    if load is None:
        if doctor_rows.under_pytest():
            return _refused(
                name, "_nested_tree_check",
                "check_tree_health(_load_flightdeck=lambda: <fake>, "
                "tree_path=<tmp>) on a fixture tree file; a suite must never "
                "read the operator's ~/.flightdeck")
        load = _load_flightdeck_default
    fd = load()
    try:
        entries = fd.registry.load_registry(registry_path)
        names = [p.name for p in entries]
    except Exception as exc:  # noqa: BLE001 — an unreadable registry is a fact
        return {"name": name, "ok": False, "fatal": False,
                "detail": f"registry could not be read: {exc}",
                "fix": "Repair the registry file (flightdeck.core.registry) — "
                       "hscc keeps it byte-identical otherwise."}
    path = tree_path or fd.tree.resolve_tree_path(registry_path)
    try:
        t = fd.tree.load_tree(str(path), registry_names=names)
    except fd.tree.TreeError as exc:
        return {"name": name, "ok": False, "fatal": False,
                "detail": f"{path} is not usable: {exc} — hscc never "
                          "rewrites it",
                "fix": f"Fix {path} by hand per the error, or move it aside "
                       "to step out of nested projects; stand-alone projects "
                       "keep working either way."}
    if t is None:
        return {"name": name, "ok": True, "fatal": False,
                "detail": f"no tree file at {path} — nested projects are not "
                          "in use (nothing to check)", "fix": ""}
    return {"name": name, "ok": True, "fatal": False,
            "detail": f"{len(t.nodes)} node(s) at {path} — valid", "fix": ""}


def _load_flightdeck_default():
    return _load_flightdeck()


# ---------------------------------------------------------------------------
# 2. one-writer lock state
# ---------------------------------------------------------------------------

def check_lock_state(name: str = CHECK_NAME_LOCK, *, hermes_root=None,
                     patches_dir=None,
                     _history: Optional[Callable] = None) -> dict:
    """Is the 0021 dispatch-gate patch in the Hermes checkout's history?

    Presence of the patch is ALL this row can honestly read from a static
    pass; the hook only loads when the gateway (re)starts with the patched
    tree and the hscc plugin registers a gate. The green detail says both,
    so "the lock says whether it is real" is never inverted into an
    over-claim.
    """
    import apply_patches  # noqa: PLC0415 — sibling module, same leg

    root = Path(hermes_root) if hermes_root else \
        _default_home() / "hermes-agent"
    if not root.is_dir():
        return {"name": name, "ok": False, "fatal": False,
                "detail": f"no Hermes checkout at {root} — the dispatch-gate "
                          "patch cannot be present",
                "fix": "Install Hermes at the runtime root (see "
                       "doctor_hermes_runtime), then run `hscc bootstrap "
                       "--yes` and restart the gateway."}
    pdir = Path(patches_dir) if patches_dir else \
        _repo_root() / "patches" / "hermes"
    subjects = [apply_patches.patch_subject(p)
                for p in sorted(pdir.glob(LOCK_PATCH_PREFIX + "*.patch"))]
    subjects = [s for s in subjects if s]
    from_files = True
    if not subjects:
        # 2.24.0 defect (t_4d99f345): an INSTALLED payload ships no patches/
        # folder, and this branch told the operator "the dispatch gate is not
        # shipped here" while their running Hermes carried the carrier. The
        # patch file is one way to learn the carrier's identity, not the only
        # one: fall back to the named 0021 subject and read the RUNNING
        # CHECKOUT, which is the thing the row is actually about.
        subjects = [apply_patches.CARRIER_0021_SUBJECT]
        from_files = False
    if _history is None:
        if doctor_rows.under_pytest():
            return _refused(
                name, "_nested_lock_check",
                "check_lock_state(hermes_root=<fake>, patches_dir=<fake>, "
                "_history=lambda root: [...]) — a suite must never read the "
                "live checkout")
        _history = apply_patches._history_subjects
    present = _history(root)
    if present is None:
        return {"name": name, "ok": False, "fatal": False,
                "detail": f"git history unreadable at {root} — the "
                          "dispatch-gate patch cannot be verified",
                "fix": f"Check the checkout (`git -C {root} status`), then "
                       "re-run doctor."}
    if not any(apply_patches._already_applied(s, present) for s in subjects):
        return {"name": name, "ok": False, "fatal": False,
                "detail": "one-writer lock NOT active — the 0021 "
                          "dispatch-gate patch is not applied in "
                          f"{root} (cards declaring `Uses:`/`Waits for:` "
                          "are held, never implied)",
                "fix": "Run `hscc bootstrap --yes` (the patch stage applies "
                       "0021), then restart the gateway once it is green."}
    detail = ("0021 dispatch-gate patch is in the checkout history — "
              "it loads when the gateway (re)starts with the patched "
              "tree; restart after any patch application")
    if not from_files:
        detail += (f" (read from {root}: no {LOCK_PATCH_PREFIX}*.patch file "
                   f"in {pdir} — this installed payload ships no patches/ "
                   "folder, which says nothing about the runtime)")
    return {"name": name, "ok": True, "fatal": False,
            "detail": detail, "fix": ""}


# ---------------------------------------------------------------------------
# 3. sync drift
# ---------------------------------------------------------------------------

def _load_sync_default():
    proj = str(_repo_root() / "hscc-project")
    if proj not in sys.path:
        sys.path.insert(0, proj)
    from flightdeck.core import hermes_sync  # noqa: PLC0415
    return hermes_sync


def check_sync_drift(name: str = CHECK_NAME_SYNC, *, entries=None,
                     _load_sync: Optional[Callable] = None) -> dict:
    """Every registry entry vs the shared Hermes store: present, and its
    ``<name>-orch`` attached. Read-only through hermes_sync's public
    loaders — the same match path ``sync-hermes`` walks, so the row and the
    verb can never disagree."""
    load = _load_sync
    if load is None:
        if doctor_rows.under_pytest():
            return _refused(
                name, "_nested_sync_check",
                "check_sync_drift(entries=[...], _load_sync=lambda: <fake "
                "hermes_sync>) — a suite must never open the shared "
                "projects.db")
        load = _load_sync_default
    if entries is None:
        fd = _load_flightdeck()
        try:
            entries = fd.registry.load_registry(None)
        except Exception as exc:  # noqa: BLE001 — a fact, reported
            return {"name": name, "ok": False, "fatal": False,
                    "detail": f"registry could not be read: {exc}",
                    "fix": "Repair the registry file; drift is unknown until "
                           "it reads."}
    if not entries:
        return {"name": name, "ok": True, "fatal": False,
                "detail": "no registry entries — nothing to sync", "fix": ""}
    mod = load()
    pdb = mod._load_projects_db()
    profiles = mod._load_profiles()
    db = pdb.connect()
    drift, skipped, found = [], [], 0
    try:
        for entry in entries:
            entry_name = entry.name
            repo = entry.repo
            orch = f"{entry_name}-orch"
            if not profiles.profile_exists(orch):
                skipped.append(entry_name)
                continue
            match = None
            for view in (orch, mod.DEFAULT_PROFILE):
                match = pdb.find_by_primary_path(
                    db, repo, include_archived=True, profile=view)
                if match is not None:
                    break
            # An attached orchestrator is the trace a sync run leaves; a
            # person's own Hermes project on the same folder is not.
            if match is not None and orch in (
                    getattr(match, "agents", None) or []):
                found += 1
            if match is None:
                drift.append(f"{entry_name}: not in the store")
            elif getattr(match, "archived", False):
                drift.append(f"{entry_name}: store project "
                             f"{getattr(match, 'slug', None)} is archived")
            elif orch not in (getattr(match, "agents", None) or []):
                drift.append(f"{entry_name}: {orch} not attached")
    finally:
        try:
            db.close()
        except Exception:  # noqa: BLE001 — close is best-effort
            pass
    if drift and not found:
        # Never synced: no entry has its orchestrator in the store, so
        # nobody opted in.
        # "Nothing changes until they opt in" also means no standing
        # warning on a machine that does not use this.
        return {"name": name, "ok": True, "fatal": False,
                "detail": f"not in use: none of the {len(drift)} registry "
                          "entries is synced to the shared Hermes store "
                          "(`hscc project sync-hermes` adds them, optional)",
                "fix": ""}
    parts = []
    if drift:
        parts.extend(drift[:5])
        if len(drift) > 5:
            parts.append(f"…and {len(drift) - 5} more")
    if skipped:
        parts.append(f"skipped (no orchestrator profile yet): "
                     f"{', '.join(skipped[:5])}")
    detail = "; ".join(parts) if parts else \
        f"{len(entries)} registry entries are all in the store with their " \
        "orchestrators attached"
    if drift:
        return {"name": name, "ok": False, "fatal": False,
                "detail": detail,
                "fix": "Run `hscc project sync-hermes` to close the drift "
                       "(it only adds missing entries/agents; it never "
                       "renames, archives or takes over)"}
    return {"name": name, "ok": True, "fatal": False, "detail": detail,
            "fix": ""}


# ---------------------------------------------------------------------------
# registry dispatch (t_ca46414d pattern)
# ---------------------------------------------------------------------------

def doctor_check(tree_row=None, lock_row=None, sync_row=None):
    """The registry entry point — ``doctor_rows.build_row`` calls exactly
    ``feature.doctor_check(**context)``, and each row forwards ONLY the
    ``row_kwargs`` name it declares (``nested_tree_row`` /
    ``nested_lock_row`` / ``nested_sync_row``). ``run_doctor`` supplies each
    name's value as doctor's own CHECK_NAME constant, so dispatch keys on an
    existing constant — no new string vocabulary between the two files.
    Called bare (possible only when no marker and no seam are in sight — a
    direct human call), runs all three and aggregates."""
    dispatch = {
        CHECK_NAME_TREE: check_tree_health,
        CHECK_NAME_LOCK: check_lock_state,
        CHECK_NAME_SYNC: check_sync_drift,
    }
    for key in (tree_row, lock_row, sync_row):
        if key is not None:
            return dispatch[key]()
    results = [check_tree_health(), check_lock_state(), check_sync_drift()]
    bad = [r for r in results if not r["ok"]]
    return {"name": "nested rows group (tree health + lock state + sync "
                    "drift)",
            "ok": not bad, "fatal": False,
            "detail": "; ".join(r["detail"] for r in results),
            "fix": "; ".join(r["fix"] for r in bad) or ""}
