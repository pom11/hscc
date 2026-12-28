"""Local registry of proven fl2va (first+last keyframe) smokes (t_56a587d0).

The story: the video_gen/openai_compat payload's ``_MODEL_CAPS`` table marks a
model ``supports_fl2va`` on SERVER-DOC evidence — belief. An unproven feature
is refused at the moment of USE, never at install (the closed PR 1140 made
bootstrap and the release check stop for everybody over exactly this; that
shape blocked the next release and every user update for one untested wire
guess). This module is the unlock side of the use-time gate: it owns the
record store that ``scripts/gb10_fl2va_smoke.py`` writes after a REAL
first+last keyframe job completes, and the ``doctor_check`` verdict that
reports it.

Store facts (all pinned by tests/test_fl2va_smoke.py):

* One file, ``~/.hscc/video_gen_fl2va_smoke.json`` — at the ``.hscc`` ROOT,
  NOT in ``state/``: a record written once per smoke is not a daemon stream,
  and anything under ``state/`` inherits ``verify.check_daemon_streams``'
  freshness sweep and reads ``stale`` forever on a healthy box.
* The record NEVER lives in the repo. Committing a smoke record was the old
  design's second mistake: it made one operator's GB10 run a fleet-wide
  unlock, and made every PR touching the payload re-prove it.
* A record unlocks exactly one model, matched through ``normalize_model``
  (``MiniMax-H3`` / ``minimax_h3.edge`` style served aliases of the same
  family match the table's prefix key). Only ``status == "pass"`` unlocks.
* Writers go through :func:`write_pass_record` — atomic, replaces the prior
  record for the same model, keeps everybody else's. A failed write RAISES:
  the record's whole job is a promise to the caller ("you may now send
  unproven fl2va"), and a lost promise must not read as kept.

The plugin-side reader (``install/hscc-plugins/video_gen/openai_compat``) is
a deliberate copy of the two constants below — the payload deploys standalone
and never imports repo modules; the drift pin lives in
tests/test_fl2va_smoke.py. Address hygiene: a record carries a node LABEL
(``gb10_node``), never a host or URL.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone

#: The one file name — pinned against the plugin reader's copy.
RECORDS_FILE = "video_gen_fl2va_smoke.json"

#: Schema version of the records document (writer and reader agree on it).
RECORDS_VERSION = 1

#: Doctor row name; ``doctor.py``'s ``_FL2VA_SMOKE_CHECK_NAME`` must stay
#: byte-identical (pinned in tests/test_doctor_row_registry.py's sibling).
CHECK_NAME = "fl2va smokes (proven last-frame models)"


def normalize_model(model: "object") -> str:
    """``MiniMax-H3`` / ``minimax_h3`` -> ``minimakh3`` (keeps dots for
    versions). Byte-equal in behaviour to the plugin's ``_normalize_model``
    (the two are pinned by a shared-table test)."""
    return re.sub(r"[^a-z0-9.]+", "", str(model or "").lower())


def default_records_path() -> str:
    """``~/.hscc/video_gen_fl2va_smoke.json``, resolved at CALL time via ONE
    full-string ``expanduser`` — no env override: a file is read by other
    processes, so a per-process relocation is a read of a directory nothing
    writes to (the ``cron_watchers.py`` lesson)."""
    return os.path.expanduser(os.path.join("~", ".hscc", RECORDS_FILE))


def records_path(root: "str | None" = None) -> str:
    """The records file under ``root`` (a test/caller relocation), else the
    HOME-derived default. ONE root per call, threaded through every read."""
    if root is not None:
        return os.path.join(str(root), RECORDS_FILE)
    return default_records_path()


def load_records(path: str) -> "tuple[list, str | None]":
    """Return ``(records, error)``. A missing file is benign — ``([], None)``;
    anything unreadable or of the wrong shape is an error STRING the caller
    must treat as "nothing is proven"."""
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except FileNotFoundError:
        return [], None
    except NotADirectoryError:
        return [], f"{path}: parent directory missing"
    except OSError as exc:
        return [], f"{path}: {exc}"
    except ValueError as exc:
        return [], f"{path}: malformed JSON ({exc})"
    if not isinstance(doc, dict) or not isinstance(doc.get("smokes"), list):
        return [], f"{path}: expected an object with a 'smokes' list"
    return [r for r in doc["smokes"] if isinstance(r, dict)], None


def passing_models(path: str) -> "set[str]":
    """Normalized ids holding a ``status: "pass"`` record. An error reading
    the store answers the empty set — fail-closed at use, silently (the
    doctor row is the surface that reports the unreadability loudly)."""
    records, error = load_records(path)
    if error:
        return set()
    return {normalize_model(r.get("model"))
            for r in records
            if str(r.get("status", "")).lower() == "pass"}


def has_passing_smoke(model: str, root: "str | None" = None,
                      path: "str | None" = None) -> bool:
    """True iff a passing record names ``model`` (normalized). The plugin
    mirrors this predicate; keep the two agreeable by editing both."""
    target = normalize_model(model)
    return bool(target) and target in passing_models(
        path if path is not None else records_path(root))


def write_pass_record(model: str, gb10_node: str, notes: str = "",
                      root: "str | None" = None,
                      path: "str | None" = None,
                      recorded_at: "str | None" = None) -> dict:
    """Record a passing smoke for ``model``, replacing any prior record for
    it (normalized match) and leaving other records untouched. Returns the
    record written.

    Atomic: tmp file in the SAME directory, ``os.replace`` — a cross-device
    replace would silently fall back to a non-atomic copy, the failure this
    idiom exists to avoid. A failed write RAISES (see module docstring: a
    promise that failed to land must not read as kept), and the tmp corpse
    is unlinked on the exception path so the next reader cannot trip it.
    """
    if not normalize_model(model):
        raise ValueError("model is required")
    if not str(gb10_node or "").strip():
        raise ValueError("gb10_node (a node LABEL, never a host) is required")
    path = path if path is not None else records_path(root)
    records, error = load_records(path)
    if error:
        raise ValueError(f"refusing to overwrite an unreadable store: {error}")
    norm = normalize_model(model)
    kept = [r for r in records if normalize_model(r.get("model")) != norm]
    record = {
        "model": str(model),
        "status": "pass",
        "task_type": "fl2va",
        "gb10_node": str(gb10_node).strip(),
        "recorded_at": recorded_at or datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"),
    }
    if notes:
        record["notes"] = notes
    kept.append(record)
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump({"version": RECORDS_VERSION, "smokes": kept},
                      fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return record


# ── doctor ────────────────────────────────────────────────────────────────────

def _verdict(ok: bool, detail: str, fix: str = "") -> dict:
    # INFO-only row by the card's ruling: fatal is False on EVERY path —
    # absent records, green records, even an unreadable store. An unproven
    # fl2va is a fact about a feature, never a reason to stop a bootstrap.
    return {"name": CHECK_NAME, "ok": ok, "detail": detail, "fix": fix,
            "fatal": False}


def doctor_check(root: "str | None" = None) -> dict:
    """One-line report over the local smoke store. Import through
    ``doctor.py``'s ``_load_fl2va_smoke``; ``row_kwargs=()`` upstream means
    tests reach it only via ``root=`` (or the ``_fl2va_smoke_check`` seam)."""
    if root is None:
        try:
            import doctor_rows
            fenced = doctor_rows.under_pytest()
        except ImportError:  # standalone probe — no suite to fence against
            fenced = False
        if fenced:
            return _verdict(
                False,
                "fl2va smoke check refused inside a pytest process — "
                "pass root=<tmp home> or inject _fl2va_smoke_check",
                "A suite must never read the operator's ~/.hscc; build a "
                "tmp root with fl2va_smoke.write_pass_record instead.")
    path = records_path(root)
    records, error = load_records(path)
    if error:
        return _verdict(
            False,
            f"smoke records at {path} unreadable: {error}",
            f"repair or delete {path}, then re-run "
            "scripts/gb10_fl2va_smoke.py to record a fresh pass")
    if not records:
        return _verdict(
            True,
            "no fl2va smokes recorded yet — table-granted models refuse "
            "last-frame requests at use until a pass is recorded "
            "(scripts/gb10_fl2va_smoke.py)")
    summary = ", ".join(
        f"{r.get('model', '?')} {str(r.get('status', '?')).lower()}"
        for r in records)
    return _verdict(True,
                    f"{len(records)} fl2va smoke record(s): {summary}")
