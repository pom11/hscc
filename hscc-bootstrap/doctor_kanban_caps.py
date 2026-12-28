"""Doctor row: are the dispatch caps synced to every profile? (t_100699c2).

The 2026-12-25 incident class this retires: ``hermes kanban dispatch`` run
under a profile resolves ``kanban.max_in_progress`` /
``max_in_progress_per_profile`` from THAT home's config — a profile file
without them is an UNCAPPPED dispatch entry, config-legal and silent.
Bootstrap propagation (``enable_plugins.ensure_kanban_caps_everywhere``)
makes the fleet's steady state true; this row is the standing check that it
stayed true: root declares positive caps and every on-disk profile config
carries them, equal and int.

Reads reuse the propagation's own readers (``_root_kanban_caps`` acceptance,
``_load_config_preserving``, ``skill_guard.discover_profiles``) — a verdict
re-implemented here would drift from the writer it audits.

Carve-out declared to the registry (skill hscc-doctor-row): this row's
inputs are the install-tree configs that the installers WRITE honouring a
passed ``hermes_home=``, so it may receive the root (row_kwargs=
("hermes_home",)); without a seam under pytest it refuses rather than
reading the operator's live home.
"""
from __future__ import annotations

import os
import sys

CHECK_NAME = "kanban dispatch caps synced to every profile"

#: Twin literal of ``cluster_template.CAPS_RECORD_NAME`` (hscc-cluster): the
#: bootstrap leg never imports the cluster leg, and a shared module for one
#: filename invites a drift nobody can bisect. Written by
#: ``_apply_caps_declaration`` beside the config it resolves AND (since
#: t_6d1a393d) by a bootstrap run that carried an explicit cap directive
#: (``enable_plugins._write_caps_record``) — the row's own fix text points
#: at exactly that bootstrap run, so it had to be a writer too or the fix
#: could never clear this comparison. A fill-only bootstrap run still
#: records nothing: it resolved nothing FROM. Either way this is the
#: comparison WANTED 3 asked for: LIVE root caps vs the last values a
#: governed run resolved, NEVER vs the template (a fresh-install start
#: pair; template-vs-live 6/2-vs-10/3 is not drift).
RECORD_NAME = "caps-last-set.json"


def refused() -> dict:
    """In-suite refusal: the live home is the operator's, never a fixture's."""
    return {"name": CHECK_NAME, "ok": False, "fatal": False,
            "detail": "kanban-caps row refused inside a pytest process — no "
                      "hermes_home seam given",
            "fix": "Pass doctor_check(hermes_home=<tmp fixture root>) from a "
                   "fixture home, or inject _kanban_caps_check into "
                   "run_doctor(); a suite must never read the operator's "
                   "~/.hermes/config.yaml."}


def doctor_check(hermes_home=None) -> dict:
    """GREEN only when root declares positive caps and every profile config
    on disk carries them, equal and int. Offenders are named with both sides
    of the drift; a profile without config.yaml declares nothing."""
    if hermes_home is None and "pytest" in sys.modules:
        return refused()

    import enable_plugins as ep
    from skill_guard import discover_profiles

    name = CHECK_NAME
    home = hermes_home or os.environ.get("HERMES_HOME") \
        or os.path.expanduser("~/.hermes")
    root = ep.backup_util._hermes_root(home)
    root_path = os.path.join(root, "config.yaml")
    if not os.path.isfile(root_path):
        return {"name": name, "ok": False, "fatal": False,
                "detail": f"no root config at {root_path}",
                "fix": "run bootstrap (hscc-bootstrap/bootstrap.sh)"}
    root_cfg, _ = ep._load_config_preserving(root_path)
    want = ep._root_kanban_caps(root_cfg)
    if not want:
        return {"name": name, "ok": False, "fatal": False,
                "detail": "root config declares no positive kanban."
                          "max_in_progress / max_in_progress_per_profile — "
                          "every dispatch from a profile path is uncapped by "
                          "config (the 2026-12-25 incident posture)",
                "fix": "set kanban.max_in_progress (+ per-profile) in the ROOT "
                       "config.yaml, then re-run bootstrap"}
    bad = []
    checked = 0
    for pname, pdir in discover_profiles(root):
        path = os.path.join(str(pdir), "config.yaml")
        if not os.path.isfile(path):
            continue                            # no config declares nothing
        checked += 1
        cfg, _ = ep._load_config_preserving(path)
        k = cfg.get("kanban") if isinstance(cfg, dict) else None
        k = k if isinstance(k, dict) else {}
        for key, wv in want.items():
            cur = k.get(key)
            if type(cur) is not int or cur != wv:
                bad.append(f"{pname}: kanban.{key}="
                           f"{'missing' if cur is None else repr(cur)}"
                           f" (root: {wv})")
    if bad:
        return {"name": name, "ok": False, "fatal": False,
                "detail": f"{len(bad)} profile cap(s) missing or drifting: "
                          + "; ".join(bad[:6])
                          + (f" (+{len(bad) - 6} more)" if len(bad) > 6 else ""),
                "fix": "re-run bootstrap (enable_plugins.py) — "
                       "ensure_kanban_caps_everywhere writes root's caps into "
                       "every profile"}

    # ── live-vs-last-set dimension (t_598fae61 WANTED 3) ────────────────────
    # Compare the LIVE root values against the last values a governed
    # template apply RESOLVED (caps-last-set.json beside the config). The
    # template is NOT an input here: its 6/2 is a fresh-install start pair
    # and comparing live against it is the release-check false alarm this
    # card retired. Absence of a record is benign — bootstrap-fill-only
    # homes never had an apply to record; a CORRUPT record is never green
    # (a read that only LOOKED empty is how caps get "fixed" into drift).
    import json
    rec_path = os.path.join(root, RECORD_NAME)
    rec_note = "no caps-last-set record yet"
    if os.path.isfile(rec_path):
        try:
            with open(rec_path) as fh:
                rec = json.load(fh)
            resolved = rec.get("resolved") if isinstance(rec, dict) else None
            if not isinstance(resolved, dict):
                raise ValueError("resolved is not a mapping")
            generated = str(rec.get("generated_at", "?"))
            drift = []
            for key, entry in sorted(resolved.items()):
                if key not in ep.KANBAN_CAP_KEYS:
                    continue                   # a foreign key is history
                if not isinstance(entry, dict) or "value" not in entry:
                    raise ValueError(f"{key}: entry malformed")
                v = entry["value"]
                try:
                    want_v = int(float(v))      # mirrors the writer's
                except (TypeError, ValueError):  # _root_kanban_caps
                    raise ValueError(f"{key}: value {v!r} not int-like")
                live = want.get(key)
                if live != want_v:
                    drift.append(f"{key}: live "
                                 f"{'missing' if live is None else live}"
                                 f", last set {want_v}")
            if drift:
                return {"name": name, "ok": False, "fatal": False,
                        "detail": "caps moved since the last governed run: "
                                  + "; ".join(drift)
                                  + f" (record {generated})",
                        "fix": "move caps deliberately: re-run bootstrap or "
                               "template apply WITH HSCC_MAX_IN_PROGRESS / "
                               "HSCC_MAX_IN_PROGRESS_PER_PROFILE set, or "
                               "'hscc template apply <t> --force-caps' — any "
                               "other edit must land back on the last-set "
                               "values"}
            rec_note = f"record agrees (last set {generated})"
        except (OSError, ValueError) as e:
            return {"name": name, "ok": False, "fatal": False,
                    "detail": f"{RECORD_NAME} unreadable ({e}) — cannot "
                              "compare live caps with the last-set values",
                    "fix": "re-run a governed apply to re-record, or remove "
                           "the corrupt record"}
    return {"name": name, "ok": True, "fatal": False,
            "detail": f"{checked} profile(s) carry root's caps ("
                      + ", ".join(f"{k}={v}" for k, v in sorted(want.items()))
                      + f"); {rec_note}",
            "fix": ""}
