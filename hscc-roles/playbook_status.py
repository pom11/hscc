"""playbook_status.py — the four freshness facts about a PLAYBOOK.md, ONE reader.

t_c9c9addf (PLAYBOOK 03) makes a stale or missing playbook VISIBLE. Two
surfaces consume this module and must never disagree on a threshold, so the
facts live here and both quote it:

  * ``hscc project playbook <name>``        (flightdeck CLI, presentation only)
  * the ``project playbooks`` doctor row    (hscc-bootstrap/doctor.py)

The four facts, in order of severity:

  1. ``missing``     — no PLAYBOOK.md at all (seed it via ``project new`` /
                       ``orch-sync``; this module NEVER writes, by card rule);
  2. ``oversize``    — > 8 KB, the ceiling rule 13 of the orchestrator brief
                       puts on the file itself (SIZE_LIMIT_BYTES);
  3. ``fill_in``     — how many ``fill in`` tokens are left, i.e. how much of
                       the playbook its orchestrator has not written yet;
  4. ``days``        — days since the file was last modified (mtime);
                       ``stale`` is days >= STALE_DAYS.

Read-only law: nothing in this module creates, rewrites or touches mtime.
The doctor verdict is WARN-only — ``fatal`` is False on every path,
including the "cannot read anything" paths (a playbook being unfilled is the
operator's calendar, never an install blocker).
"""

from __future__ import annotations

import os

CHECK_NAME = "project playbooks (PLAYBOOK.md)"

PLAYBOOK_NAME = "PLAYBOOK.md"          # same file PB-1's writer creates
FILL_TOKEN = "fill in"                 # the template's unfilled marker
SIZE_LIMIT_BYTES = 8 * 1024            # rule 13: keep the file under 8 KB
STALE_DAYS = 30                        # untouched for a month = worth a WARN
_MAX_LISTED = 4                        # per-row detail stays scannable


def playbook_path(profile: str, env=None) -> str:
    """``<hermes-root>/profiles/<profile>/PLAYBOOK.md`` (never written here).

    The home ladder is the resolver's own (:func:`main_orch.hermes_root`),
    the same rung PB-1's writer and the orch resolver walk — this module
    never re-derives a home path.
    """
    import main_orch
    return os.path.join(main_orch.hermes_root(env=env),
                        "profiles", profile, PLAYBOOK_NAME)


def check_playbook(path: str, now=None) -> dict:
    """The four facts about ONE playbook file. Never raises, never writes.

    Returns ``{path, missing, size_bytes, oversize, fill_in, days, stale,
    findings}`` — ``days``/``size_bytes`` are None when the file is missing
    (there is nothing to measure), ``findings`` is the human list the CLI and
    the doctor row both print.
    """
    res = {"path": path, "missing": False, "size_bytes": None,
           "oversize": False, "fill_in": 0, "days": None, "stale": False,
           "findings": []}
    try:
        if not os.path.isfile(path):
            res["missing"] = True
            res["findings"].append("missing")
            return res
        stat = os.stat(path)
        res["size_bytes"] = stat.st_size
        if stat.st_size > SIZE_LIMIT_BYTES:
            res["oversize"] = True
            res["findings"].append(
                f"{res['size_bytes']} B over the {SIZE_LIMIT_BYTES} B limit")
        with open(path, encoding="utf-8", errors="replace") as fh:
            res["fill_in"] = fh.read().count(FILL_TOKEN)
        if res["fill_in"]:
            res["findings"].append(
                f"{res['fill_in']} '{FILL_TOKEN}' left")
        import time
        days = int(((time.time() if now is None else now) - stat.st_mtime)
                   // 86400)
        res["days"] = max(days, 0)
        if res["days"] >= STALE_DAYS:
            res["stale"] = True
            res["findings"].append(f"unchanged for {res['days']} d")
    except OSError as exc:
        # Unreadable reads as a finding, never as a crash or a silent clean.
        res["missing"] = True
        res["findings"].append(f"unreadable: {type(exc).__name__}")
    return res


def _wanted_profiles(registry_path=None, env=None, hscc_dir=None) -> list:
    """(label, profile) pairs to check: the main orchestrator + every registry project.

    Resolution reuses the ONE orchestrator resolver (``orchestrators``): the
    main identity first, then ``<project>-orch`` per registry row.
    ``hscc_dir`` is the main-identity seam (where bootstrap stores
    ``main-orchestrator.json``); a registry that cannot be parsed raises —
    :func:`doctor_check` turns that into an honest UNVERIFIED WARN, never a
    guess.
    """
    import orchestrators
    main = orchestrators.main_identity(hscc_dir)
    wanted = [(main["project"], main["profile"])]
    for row in orchestrators._load_projects(registry_path):
        name = row.get("name")
        if name:
            wanted.append((name, f"{name}-orch"))
    return wanted


def doctor_check(registry_path=None, env=None, hscc_dir=None, now=None) -> dict:
    """The fleet-wide doctor verdict: WARN-only, never raises, never fatal.

    ``registry_path``/``env``/``hscc_dir`` are the caller-threaded seams
    (tests pass tmp fixtures; the human CLI run passes nothing and reads the
    ambient ``HSCC_REGISTRY``/``HERMES_HOME``/``~/.hscc``). A registry that
    cannot be read is reported UNVERIFIED-with-reason, the one posture a
    doctor may not fake.
    """
    res = {"name": CHECK_NAME, "ok": True, "fatal": False,
           "detail": "", "fix": ""}
    try:
        wanted = _wanted_profiles(registry_path, env, hscc_dir)
    except Exception as exc:                       # noqa: BLE001 - never fatal
        res.update(ok=False,
                   detail=f"UNVERIFIED — registry unreadable ({type(exc).__name__})",
                   fix="Point the check at a readable registry "
                       "(HSCC_REGISTRY) or fix ~/.flightdeck/registry.yaml.")
        return res
    findings = []
    for label, profile in wanted:
        facts = check_playbook(playbook_path(profile, env=env), now=now)
        if facts["findings"]:
            findings.append(f"{label}: " + ", ".join(facts["findings"]))
    if findings:
        shown = findings[:_MAX_LISTED]
        more = len(findings) - len(shown)
        res["ok"] = False
        res["detail"] = ("; ".join(shown)
                         + (f" (+{more} more)" if more > 0 else ""))
        res["fix"] = ("seed a missing PLAYBOOK.md via `hscc project repair` / "
                      "`orch-sync`; an existing one is the orchestrator's own "
                      "to fill, trim and refresh")
    else:
        res["detail"] = f"{len(wanted)} playbook(s) present, filled, current"
    return res
