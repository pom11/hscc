"""Fan the canonical ``<project>-project`` skill from its orchestrator to other profiles.

The supply side of the ``Unknown skill(s)`` worker-death class (t_987dfe8b). The
canonical copy of a project skill lives in the ``<project>-orch`` profile's own
skills tree — that is where the orchestrator authors and keeps it (measured:
``vigil-project`` / ``gateclerk-project`` / ``bc-ai-connector-project`` all live
there; distribution to worker profiles was a manual ``cp`` with no tool). This
module copies it, on demand, into named profiles — the shapes the manual
pattern never got wrong:

* **Guard-first** (``skill_guard.resolution`` + ``skill_guard.guard_write``,
  the same posture ``orch_sync`` / ``install_review_skill.plan_home`` pass
  through): a name is never written into a tree that already resolves it from
  ANOTHER path — a blind fan creates exactly the collision that kills spawns
  with ``Unknown skill(s)``, the incident this verb exists to shrink.
* **No-churn**: a copy that already resolves at the intended target is left
  byte-identical, even when its content differs from the canonical
  (``install_review_skill``: churn is what created June's collision). Only an
  explicit ``force`` replaces it, and then only via a dated backup.
* **Never delete, always back up**: a forced replace MOVES the old copy to
  ``<profile>/skills-backups/`` — a sibling of the scanned tree, never inside
  it (``install_review_skill._backups_dir`` is the precedent: a ``.bak-*`` dir
  under ``skills/`` is itself a scan candidate). Nothing here removes content.

The target location is always the profile's ``skills/<skill>`` top level: one
documented destination for every fan. ``resolution`` is consulted over the
profile's FULL scan set (own tree + ``skills.external_dirs``) so a copy living
under a category dir still reads present and the fan never duplicates it.
"""

from __future__ import annotations

import os
import shutil
import sys

#: Verb-level exit codes, same convention as hscc.py's HOME_FLAG contract:
#: 2 = refused before any write, 1 = a per-target failure after writes began,
#: 0 = clean (skips and warnings are clean outcomes, reported per target).
EXIT_REFUSED = 2
EXIT_TARGET_FAILED = 1


def _import_skill_guard():
    """Import the sibling ``hscc-bootstrap/skill_guard`` payload.

    Same lazy sibling-import pattern as ``orchestrators.skill_guard_is_reviewer``
    (string concat, NOT os.path.join with os.sep — os.sep is absolute).
    """
    sibling = (os.path.dirname(os.path.abspath(__file__))
               + os.sep + ".." + os.sep + "hscc-bootstrap")
    if sibling not in sys.path:
        sys.path.insert(0, sibling)
    import skill_guard
    return skill_guard


def find_skill(source_root: str, name: str):
    """The canonical copy of ``name`` under *source_root* (relative path), or
    None. Category copy beats a top-level one; ties break alphabetically —
    same rule as ``orch_sync.find_skill``.
    """
    hits = []
    for root, _dirs, files in os.walk(source_root):
        if os.path.basename(root) == name and "SKILL.md" in files:
            rel = os.path.relpath(root, source_root)
            hits.append((-rel.count(os.sep), rel))
    return sorted(hits)[0][1] if hits else None


def _dir_fingerprint(d: str):
    """Content fingerprint (sorted per-file sha256) of a skill dir, or None
    when unreadable. Directory names and mtimes deliberately excluded — a
    re-copy to a different path must read identical."""
    import hashlib
    files = []
    for root, dirs, names in os.walk(d):
        dirs.sort()
        for n in sorted(names):
            p = os.path.join(root, n)
            rel = os.path.relpath(p, d)
            try:
                with open(p, "rb") as fh:
                    files.append((rel, hashlib.sha256(fh.read()).hexdigest()))
            except OSError:
                return None
    return tuple(files)


def _target_dir(profile_dir: str) -> str:
    return os.path.join(os.path.abspath(profile_dir), "skills")


def fan_one(skill_guard, project: str, profile_dir: str, src_root: str,
            src_rel: str, *, dry_run: bool = False, force: bool = False,
            stamp: str | None = None) -> dict:
    """One profile's decision + (unless dry_run) write for skill
    ``<project>-project``. Returns a per-target report; never raises on
    business outcomes, only on real IO surprises."""
    name = f"{project}-project"
    profile_dir = os.path.abspath(profile_dir)
    skills_dir = _target_dir(profile_dir)
    target = os.path.join(skills_dir, name)
    report = {"profile": os.path.basename(profile_dir), "skill": name,
              "action": "write", "reason": "not present",
              "backup": None, "resolves_to": None}

    if not os.path.isdir(profile_dir):
        report.update(action="error", reason="no such profile dir")
        return report

    if skill_guard.bundled_seeding_opted_out(profile_dir) and not force:
        report.update(
            action="skipped-opt-out",
            reason=f"profile carries {skill_guard.NO_BUNDLED_MARKER} — bundled-"
                   "seeding opt-out; pass --force to fan here anyway")
        return report

    roots = skill_guard.profile_skill_roots(profile_dir)
    disabled = skill_guard.disabled_skills_for_home(profile_dir)
    res = skill_guard.resolution(roots, name, disabled=disabled)
    state = res["state"]

    if state == "collision":
        # hermes would refuse this name for the profile — the fan cannot fix
        # an existing collision, only stop feeding it. Report, never write.
        report.update(action="skip-collision",
                      reason="name already collides at "
                             + ", ".join(res["paths"]) + " — left alone")
        return report
    if state == "disabled":
        report.update(
            action="skip-disabled",
            reason=f"already present at {', '.join(res['paths'])} but listed "
                   "under skills.disabled — a preload spawn still counts it "
                   "missing; un-disable it in the profile config",)
        return report
    if state == "ok":
        target_real = os.path.realpath(target)
        resolved_here = any(os.path.realpath(p) == target_real
                            for p in res["paths"])
        if not resolved_here:
            report.update(action="skip-collision",
                          reason="name already resolves from "
                                 + ", ".join(res["paths"]) + " (a second copy "
                                 "would create a collision)")
            return report
        # Already resolves exactly where we would write it — no-churn law.
        ident = (_dir_fingerprint(src := os.path.join(src_root, src_rel))
                 == _dir_fingerprint(target))
        report["resolves_to"] = target
        if ident:
            report.update(action="noop-identical",
                          reason="already installed here, content identical")
            return report
        if not force:
            report.update(
                action="skip-stale",
                reason="resolves here but content differs from the "
                       f"canonical ({os.path.join(src_root, src_rel)}); pass "
                       "--force to refresh (the old copy is kept as a dated "
                       "backup, never deleted)")
            return report
    elif state != "missing":  # defensive: an unexpected verdict writes nothing
        report.update(action="error",
                      reason=f"unrecognized resolution state '{state}' — "
                             "nothing written")
        return report

    # Belt-and-braces (install_review_skill.plan_home pattern): the write goes
    # through the shared collision guard even though resolution() said OK.
    guard = skill_guard.guard_write(skills_dir, name, name,
                                    extra_roots=[str(r) for r in roots[1:]])
    if not guard["write"] and guard["action"] != "noop-resolves":
        report.update(action="skip-collision", reason=guard["reason"])
        return report

    src = os.path.join(src_root, src_rel)
    if dry_run:
        report["action"] = "would-" + ("force-replace" if state == "ok" else
                                       "write")
        return report

    if state == "ok":  # forced replace of a resolving copy — always back up
        backups = os.path.join(os.path.dirname(skills_dir), "skills-backups")
        os.makedirs(backups, exist_ok=True)
        bak = os.path.join(backups, f"{name}.bak-{stamp}")
        shutil.move(target, bak)
        report["backup"] = bak
    os.makedirs(skills_dir, exist_ok=True)
    shutil.copytree(src, target, symlinks=True)
    report["action"] = ("force-replaced" if state == "ok" else "installed")
    report["resolves_to"] = target
    return report


def fan_project_skill(project: str, profiles_dir: str, targets, *,
                      source_root: str | None = None,
                      dry_run: bool = False, force: bool = False,
                      stamp: str | None = None) -> dict:
    """Fan ``<project>-project`` from the canonical tree into each named profile.

    ``source_root`` defaults to ``<profiles_dir>/<project>-orch/skills`` — the
    orchestrator's own tree is the canonical (reviewer ruling, t_987dfe8b).
    Refusals raise nothing: check ``report["refused"]`` for an
    ``{"code", "reason"}`` dict when the run wrote nothing at all
    (exit-code mapping is the CLI's job).
    """
    sg = _import_skill_guard()
    name = f"{project}-project"
    src_root = os.path.abspath(os.path.expanduser(source_root)) if source_root \
        else os.path.join(os.path.abspath(profiles_dir), f"{project}-orch", "skills")
    report = {"project": project, "skill": name, "source": src_root,
              "dry_run": dry_run, "refused": None, "targets": []}

    if not os.path.isdir(src_root):
        report["refused"] = {
            "code": EXIT_REFUSED,
            "reason": f"no canonical skills tree at {src_root} — the "
                      f"<project>-orch profile is the canonical; pass "
                      "--from DIR to override"}
        return report
    src_rel = find_skill(src_root, name)
    if src_rel is None:
        report["refused"] = {
            "code": EXIT_REFUSED,
            "reason": f"canonical '{name}' not found under {src_root} — the "
                      "orchestrator must author it there first"}
        return report

    if not targets:
        report["refused"] = {"code": EXIT_REFUSED,
                             "reason": "no --to profiles given"}
        return report

    profiles_root = os.path.abspath(profiles_dir)
    for t in targets:
        pdir = os.path.abspath(os.path.expanduser(t))
        if os.path.isabs(t) or os.sep in t.strip(os.sep):
            # An explicit path is fine only INSIDE the resolved profiles root:
            # a stray absolute must never fan an arbitrary tree.
            if os.path.commonpath([pdir, profiles_root]) != profiles_root:
                report["targets"].append({
                    "profile": os.path.basename(pdir), "skill": name,
                    "action": "error",
                    "reason": f"target {pdir} is outside {profiles_root} — "
                              "refused", "backup": None,
                    "resolves_to": None})
                continue
        else:
            pdir = os.path.join(profiles_root, t)
        report["targets"].append(
            fan_one(sg, project, pdir, src_root, src_rel,
                    dry_run=dry_run, force=force, stamp=stamp))
    return report
