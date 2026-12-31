"""Copy HSCC plugin files from the work repo into the Hermes runtime dir.

The repo is the source of truth; bootstrap installs a copy into
``~/.hermes/plugins/`` so the git checkout and the runtime dir stay separate
(edit in the repo, run bootstrap, runtime updates — a real user install).

Fixed point first (t_76bb199c): a deployed entry already byte-identical to
the payload (two-way compare over the shipped set, caches/pyc excluded) is
SKIPPED — no backup dir, no overwrite, no mtime touch — so re-runs converge
instead of moving the whole deployed tree into a fresh timestamped backup on
every pass. Backup-then-overwrite then applies only to entries that actually
differ: an existing runtime ``<dir>`` is moved aside to a sibling
``plugins-backups/<dir>.bak-<ts>`` (never inside the scanned
plugins_dir) before the fresh copy lands. Build artifacts and tests are
not shipped to the runtime dir.

Operator-drift guard (GAP-E-1, audit E t_f7d94a76; record law t_f1b0abf8):
after a successful copy the pass records WHAT IT INSTALLED at the
destination (``INSTALL_RECORD_FILE``, a plugins-root sidecar like the
carrier manifest below — never a payload file, never compared, never
backed up). Drift is then measured against THAT RECORD: a deployed file
that differs from it is an operator edit and is MOVED into
``plugins-backups/<dir>.drifted.bak-<ts>/`` and reported in the summary's
``drifted`` key; a deployed file equal to the record but different from
the incoming payload is a NORMAL UPGRADE — overwrite, no warning (the
two-way compare this guard shipped with screamed drift on every version
bump, five destinations at a time, until the warning meant nothing).
A user-deleted file is not drift. A destination with no readable record
(every install predating this check, or a corrupt record) takes the
FIRST-UPGRADE path: differing-vs-payload files are still preserved
exactly as before, but they land under ``first_run_preserved`` with
``first_run: True`` and do NOT flip the exit-3 drift signal — one plain
line naming the real folders is enough. Files are never auto-merged: the
payload wins the live path, the operator copy survives in
plugins-backups, and the drift is flagged. An operator who has decided
the payload should simply win passes ``force=True`` (``--force``), which
skips detection and overwrites as before.
The generalises the preserve precedent that previously covered only
``autodown.json`` (bootstrap.sh + preserve_autodown.py).

Derived sidecar (t_82412340): after the copies, the pass writes
``<plugins_dir>/patches/hermes/subjects.txt`` — the carrier MANIFEST the
deployed ``hermes runtime pin`` doctor row reads (see
:data:`CARRIER_MANIFEST_DIR`). It is derived by the same
``apply_patches.patch_subjects`` the row uses, never authored, and a source
with no readable ``.patch`` series emits nothing rather than an empty
manifest.
"""

import argparse
import hashlib
import importlib.util
import json
import os
import shutil
from datetime import datetime
from pathlib import Path

try:
    import backup_util
except ImportError:  # pragma: no cover - import-path robustness only
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import backup_util

# Never ship these into the runtime dir.
_EXCLUDE = {"__pycache__", ".pytest_cache", "tests", ".git"}

#: ── the carrier manifest the runtime reads (t_82412340) ────────────────────
#: ``doctor_hermes_runtime.check_runtime_pin`` decides the ``hermes runtime
#: pin`` row from the pinned tag plus the carrier MANIFEST, and its manifest
#: path is ``<its own dir>/../patches/hermes`` — which for the DEPLOYED row is
#: ``<plugins>/patches/hermes``. ``runtime-versions.json`` rides INSIDE
#: ``hscc-bootstrap`` and therefore ships, ``patches/`` is not a payload entry
#: and therefore does not: the installed row had the pin and no manifest, so
#: it could check one named carrier and nothing else, and PR #1208's
#: "a commit above the pin that is not a carrier patch" face had to be
#: skipped there — a runtime that quietly pulled upstream above the pin stayed
#: GREEN, reporting only how many commits it could not attribute.
#:
#: The install pass emits that manifest: one derived subject per line, at the
#: repo's own layout so the row's existing path convention and its existing
#: "which surface did I read" detail need no new vocabulary.
#:
#: It deliberately needs NO exception in the two deployed-vs-payload
#: comparisons: those run per PAYLOAD ENTRY (``_iter_shipped_files`` walks
#: ``repo_root/<entry>``), and this file lives at the tree ROOT, a sibling of
#: every entry — so it is neither compared for the fixed point (t_76bb199c)
#: nor reported as drift (GAP-E-1). The
#: ``test_install_emits_the_derived_manifest`` case pins exactly that: an
#: install that writes a root-level sidecar still reports nothing installed
#: extra and nothing drifted.
CARRIER_MANIFEST_DIR = "patches/hermes"


def _manifest_names():
    """(manifest dir, manifest filename) — the filename is apply_patches'.

    Imported, never re-declared: the writer and the reader of this file are
    two ends of one name, and a second literal is how an emitted manifest
    ends up somewhere the row never looks.
    """
    import apply_patches  # noqa: PLC0415 — sibling module, same leg
    return CARRIER_MANIFEST_DIR, apply_patches.CARRIER_SUBJECTS_MANIFEST


def write_carrier_manifest(repo_root, plugins_dir):
    """Emit ``<plugins_dir>/patches/hermes/subjects.txt`` for the deployed row.

    DERIVED, never authored: the list is literally
    ``apply_patches.patch_subjects(<repo_root>/patches/hermes)`` — the same
    function ``check_runtime_pin`` reads and ``apply_set`` uses to decide
    "already applied, skip". Two derivations would drift, and a drifted
    manifest is worse than none: it greens the pin row against commits that
    are not the carrier (the 2.5-cutover class of bug). The one exception
    to "literal output of that call" is that the SOURCE here is always a
    directory of patch BODIES, never one carrying a previous emission —
    see the guard below, and
    ``docs/design-carrier-manifest-installed-payload-t_82412340.md``.

    Two rules keep the row honest:

    * a source with no readable ``.patch`` series emits NOTHING. An empty
      manifest would read as "zero carriers, nothing foreign above the pin"
      — a silent pass. An ABSENT one keeps the row's green-with-count
      posture, which names what it could not verify.
    * a write failure is RETURNED, never raised and never swallowed. A
      derived sidecar must not abort an install, and a manifest that did not
      land must not be reported as if it had.

    Returns ``{"subjects": n, "path": str|None, "error": str|None}``.
    """
    import apply_patches  # noqa: PLC0415 — sibling module, same leg

    _mdir, mfile = _manifest_names()
    out = {"subjects": 0, "path": None, "error": None}
    src_dir = Path(repo_root) / _mdir
    # The SOURCE must carry patch BODIES. Without this guard a pass whose
    # source is itself a deployed tree would read back the manifest a previous
    # pass emitted and re-emit it — a self-perpetuating manifest, immune to a
    # changed series. The .patch files are the only thing that may seed one.
    if not any(src_dir.glob("*.patch")):
        return out                              # nothing to derive from
    try:
        subjects = apply_patches.patch_subjects(src_dir)
    except OSError as exc:
        out["error"] = f"cannot read {src_dir}: {str(exc)[:120]}"
        return out
    if not subjects:
        return out                              # never an empty manifest
    dst = Path(plugins_dir, _mdir, mfile)
    out["subjects"], out["path"] = len(subjects), str(dst)
    body = "\n".join(subjects) + "\n"
    try:
        if dst.is_file() and dst.read_text() == body:
            return out             # fixed point: no write, no mtime touch
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(body)
    except OSError as exc:
        out["error"] = f"cannot write {dst}: {str(exc)[:120]}"
    return out

# Extra deploy destinations for payload entries whose repo staging path is NOT
# a location Hermes' plugin scanner can discover. Hermes scans each plugins dir
# for manifests at two depths only (hermes_cli.plugins_discovery.scan_directory
# recurses ONE category level below the root), so a provider plugin staged at
# install/hscc-plugins/video_gen/<name>/ would sit four levels under
# ~/.hermes/plugins and never load. The extra dest puts a second, identical
# copy at the category level <plugins>/video_gen/<name>/, which the scanner
# keys "video_gen/openai_compat" — the exact key plugins.enabled must carry
# (user-source plugins are opt-in; bundled auto-load does not apply).
# Additive, not a redirect: the staging path still deploys under
# plugins_dir/<staging-name>, because hscc_daemon/verify.py::
# check_plugin_payload compares every payload name at its same-named deployed
# location — a redirect there would flag permanent phantom "not deployed"
# drift. Keys: repo-relative staging path; values: tuple of
# plugins_dir-relative extra destinations.
PAYLOAD_EXTRA_DESTS = {
    "install/hscc-plugins/video_gen/openai_compat": ("video_gen/openai_compat",),
}


def _ignore(_dir, names):
    """shutil.copytree ignore: drop caches/tests/pyc from the runtime copy."""
    drop = {n for n in names if n in _EXCLUDE or n.endswith(".pyc")}
    return drop


def _backups_dir(plugins_dir):
    """Return the sibling backup directory next to ``plugins_dir``."""
    return plugins_dir.parent / "plugins-backups"


def _sweep_old_backups(plugins_dir, backups_dir):
    """Move any pre-existing ``<name>.bak-<ts>`` entries out of ``plugins_dir``.

    Best-effort — never raises; silently skips anything that fails.
    """
    try:
        candidates = [e for e in plugins_dir.iterdir() if ".bak-" in e.name]
    except OSError:
        return
    if not candidates:
        return
    try:
        backups_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    for entry in candidates:
        try:
            shutil.move(str(entry), str(backups_dir / entry.name))
        except OSError:
            pass


# ── operator-drift guard (GAP-E-1, audit E t_f7d94a76) ───────────────────────
# The copy below moves the whole deployed tree to plugins-backups and lands a
# fresh payload over it. Before this guard the ONLY filter was _EXCLUDE, so a
# file the operator patched directly in ~/.hermes/plugins/ (the exact scenario
# audit E flagged for hscc.py / kanban_cli.py / kanban_blocked.py) was destroyed
# with zero signal. The precedent (bootstrap.sh + preserve_autodown.py, which
# protected autodown.json alone) is now generalised: detect deployed files that
# differ from the incoming payload by content hash, keep the operator's copy in
# plugins-backups, flag every one of them in the summary. NEVER auto-merge —
# the payload always wins the live path; the operator's version survives only
# as a preserved, named backup until the operator decides otherwise.

#: Sentinel returned by ``_detect_entry_drift`` when the deployed entry and the
#: incoming payload entry are different *shapes* (dir vs file, or a symlink) —
#: the whole old entry is destroyed, so the whole old entry is preserved.
_WHOLE_ENTRY = "*"

#: Suffix shape for the per-install collection of drifted files:
#: ``<label>.drifted.bak-<stamp>``. The ``.drifted`` marker sits BEFORE the
#: ``.bak-`` infix so backup_util groups it as its OWN family
#: (``<label>.drifted``) instead of sharing the whole-tree backup's retain
#: window — persistent drift then cannot halve the whole-tree backup history,
#: and the drift evidence keeps its own keep-N window (still machine-stamped,
#: so the pile stays self-limiting, t_9462260b).
_DRIFTED_MARK = ".drifted"


def _sha_file(path):
    """sha256 of a file's bytes; ``None`` if it cannot be read.

    An unreadable file is treated as drifted (fail-safe: preserve-and-flag,
    never silently overwrite something we could not even verify).
    """
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


def _iter_shipped_files(root):
    """Relative paths of every file the copy would ship under ``root``.

    Mirrors ``_ignore`` (the copytree filter) exactly — the drift comparison
    and the copy must never disagree about what "covered by the payload"
    means, or caches would surface as phantom drift. Only regular files: a
    symlinked dir is not descended (os.walk's default), matching how caches/
    pyc noise is excluded; the fleet payload ships no symlinked dirs.
    """
    base = Path(root)
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in _EXCLUDE)
        rel_dir = Path(dirpath).relative_to(base)
        for fn in sorted(filenames):
            if fn.endswith(".pyc"):
                continue
            rel = Path(fn) if str(rel_dir) == "." else rel_dir / fn
            yield rel.as_posix()


def _deployed_matches_payload(src, dst):
    """True when ``dst`` already holds exactly the shipped content of ``src``.

    The fixed-point test for the copy (t_76bb199c): a deployed entry that is
    content-for-content the payload needs NO copy pass at all. Skipping it is
    what lets bootstrap re-runs converge — before this check the pass moved
    the whole deployed tree into a fresh timestamped plugins-backups entry on
    EVERY re-run, churn measured at ~13k files/pass across the per-profile
    fan-out (W1 isolated-home measurement, 4 runs).

    Two-way compare over the SHIPPED set only — the exact ``_ignore`` rules
    (no caches/tests/git dirs, no ``.pyc``), so the comparison and the copy
    can never disagree about what "covered by the payload" means:

    * every shipped payload file exists at ``dst`` with identical bytes;
    * ``dst`` ships no shipped-set file the payload lacks — an operator-added
      (non-excluded) file IS a real difference and goes down the
      backup-and-drift path, never a silent skip.

    Deployed byte-compile byproducts (``__pycache__``/``*.pyc``, which Hermes
    regenerates on every import of the deployed tree) are neither compared
    nor removed here: they never ship, so they must never force a re-copy.
    An unreadable file on either side fails CLOSED (returns False): the
    backup path then decides, exactly as an unverifiable file is treated as
    drifted by ``_detect_entry_drift``.
    """
    if not (dst.exists() or dst.is_symlink()):
        return False
    if src.is_dir():
        if not dst.is_dir() or dst.is_symlink():
            return False
        src_files = {rel: _sha_file(src / rel)
                     for rel in _iter_shipped_files(src)}
        dst_files = {rel: _sha_file(dst / rel)
                     for rel in _iter_shipped_files(dst)}
        return (None not in src_files.values()
                and None not in dst_files.values()
                and src_files == dst_files)
    if dst.is_file() and not dst.is_symlink():
        digest = _sha_file(src)
        return digest is not None and digest == _sha_file(dst)
    return False


def _detect_entry_drift(src, dst):
    """Posix paths (relative to ``dst``) the copy would silently destroy.

    A deployed file is *drifted* when its content differs from the incoming
    payload file (hash compare) or it exists only on the deployed side. An
    empty list means the deployed tree is identical to what is about to be
    copied — that install overwrites silently (acceptance: a clean tree must
    not cry drift). Caller passes dirs/files as they will be copied.
    """
    if not (dst.exists() or dst.is_symlink()):
        return []
    if src.is_dir() and dst.is_dir() and not dst.is_symlink():
        incoming = {rel: _sha_file(src / rel)
                    for rel in _iter_shipped_files(src)}
        drifted = []
        for rel in _iter_shipped_files(dst):
            if rel not in incoming or _sha_file(dst / rel) != incoming[rel]:
                drifted.append(rel)
        return drifted
    if src.is_file() and dst.is_file() and not dst.is_symlink():
        return [] if _sha_file(src) == _sha_file(dst) else [_WHOLE_ENTRY]
    # dir vs file, or either side is a symlink: nothing to compare per-file;
    # the entire old entry is replaced, so the entire old entry is drifted.
    return [_WHOLE_ENTRY]


# ── install record (BOOTSTRAP-DRIFT t_f1b0abf8) ──────────────────────────────
# The two-way compare above asks "does the deployed file equal the INCOMING
# payload?" — which is the wrong question, because on an upgrade the answer is
# "no" for every file the release touched, and the operator is blamed for
# edits nobody made (measured: 2.25.1 -> 2.26.0 flagged bootstrap.sh,
# README.md, CHANGELOG.md and VERSION five times each, ×5 = the root and four
# profile homes, for zero operator edits). The right question is "does the
# deployed file equal what the LAST INSTALL wrote?" — and the only witness to
# that is a record the installer itself keeps. One file per destination
# (install_payload runs per plugins_dir, and so does its record), keyed by
# plugins_dir-relative posix path: a payload DIR contributes "<entry>/<rel>"
# keys, a payload FILE contributes "<entry>".
#
# It sits at the plugins ROOT as a hidden sidecar — the exact precedent set
# by CARRIER_MANIFEST_DIR above: the per-entry comparisons walk
# ``plugins_dir/<entry>``, so a root-level sibling is invisible to the copy,
# the fixed-point "unchanged" check and the drift walk without any exception
# list. It is likewise invisible to _sweep_old_backups (no ``.bak-`` infix).
INSTALL_RECORD_FILE = ".hscc-install-record.json"


def _install_record_path(plugins_dir):
    return Path(plugins_dir) / INSTALL_RECORD_FILE


def _load_install_record(plugins_dir):
    """The record dict, or ``None`` for "no usable record".

    A missing, unreadable, unparseable or wrongly-shaped file is ALL the
    same thing — a destination no install has certified — because a
    half-trusted record is exactly how a normal upgrade becomes a phantom
    drift again (or worse: a real edit becomes a silent overwrite).
    """
    try:
        raw = json.loads(_install_record_path(plugins_dir).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in raw.items()):
        return None
    return raw


def _write_install_record(plugins_dir, record):
    """Atomically write the merged record; returns None or an error string.

    Fixed point like every other write here (t_76bb199c): identical bytes
    means NO write and no mtime touch — a converged re-run must stay a true
    no-op, and it is (the idempotence pin snapshots mtimes of everything
    under plugins/). Atomic via same-dir tmp + ``os.replace``: a torn record
    would be a "no record" on the next pass, never a half-true one.
    """
    p = _install_record_path(plugins_dir)
    body = json.dumps(record, indent=0, sort_keys=True) + "\n"
    try:
        if p.is_file() and p.read_text() == body:
            return None
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + f".tmp-{os.getpid()}")
        try:
            tmp.write_text(body)
            os.replace(tmp, p)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
    except OSError as exc:
        # The record still on disk describes the PREVIOUS install. Left there,
        # the next upgrade would call every file this pass wrote an operator
        # edit. No record is the honest state (first-run path), so drop it.
        try:
            p.unlink()
        except OSError:
            pass
        return f"cannot write {p}: {str(exc)[:120]}"
    return None


def _payload_hashes(src, label):
    """Record keys -> sha256 for what this entry SHIPS (dir: ``label/rel``,
    file: ``label``). Unreadable payload file -> None value, which the
    merge drops: an install cannot certify a byte it never read (fail-safe
    — the next pass then sees no record for that file and preserves, never
    silently destroys).
    """
    if src.is_dir():
        out = {f"{label}/{rel}": _sha_file(src / rel)
               for rel in _iter_shipped_files(src)}
    else:
        out = {label: _sha_file(src)}
    return {k: v for k, v in out.items() if v is not None}


def _record_covers(record, label):
    """True when the record has certified ANY file of this entry."""
    return any(k == label or k.startswith(label + "/") for k in record)


def _detect_entry_drift_recorded(dst, label, record):
    """Posix paths (relative to ``dst``) differing from the INSTALL RECORD.

    Same return contract as ``_detect_entry_drift`` (paths relative to dst,
    ``_WHOLE_ENTRY`` when the entire old entry is at stake). A deployed file
    the record lacks is operator-made work and IS drift — this is the
    generalised form of the operator-extra-file case the two-way compare
    already flagged. An unreadable deployed file hashes to None, matches no
    recorded digest, and is preserved (fail-closed, as before).
    """
    if not (dst.exists() or dst.is_symlink()):
        return []
    if dst.is_dir() and not dst.is_symlink():
        drifted = []
        for rel in _iter_shipped_files(dst):
            want = record.get(f"{label}/{rel}")
            if want is None or want != _sha_file(dst / rel):
                drifted.append(rel)
        return drifted
    # deployed is a file or a symlink: the entry lands as one piece either
    # way, so one record key answers for the whole of it.
    return [] if record.get(label) == _sha_file(dst) else [_WHOLE_ENTRY]


def _preserve_drifted(label, stamp, drifted, bak, bak_dir):
    """Copy the drifted deployed files out of the whole-tree backup ``bak``.

    They already live inside ``bak`` (the whole-tree move ran first), so this
    is a pure *additional* collection:
    ``plugins-backups/<label>.drifted.bak-<stamp>/`` mirrors the deployed
    layout one-for-one. Additive by design — the whole-tree backup stays
    byte-identical to what it was before this guard existed.

    Never raises: a file that cannot be preserved is still reported
    (``preserved: False``) so the operator learns it was destroyed anyway.
    """
    dest = bak_dir / f"{label.replace('/', '__')}{_DRIFTED_MARK}.bak-{stamp}"
    records = []
    for rel in drifted:
        # ``dir`` is the ABSOLUTE path of the folder holding this file —
        # t_f1b0abf8: the warning must name a folder that exists on disk
        # (the hand-written bootstrap.sh glob ``*.bak-*-drifted/`` named a
        # shape that never existed; the report may only print paths like
        # this one).
        rec = {"path": f"{label}/{rel}" if rel != _WHOLE_ENTRY else label,
               "backup": dest.name, "dir": str(dest), "preserved": False}
        try:
            dest.mkdir(parents=True, exist_ok=True)
            if rel == _WHOLE_ENTRY:
                if Path(bak).is_dir():
                    shutil.copytree(bak, str(dest), symlinks=False)
                else:
                    shutil.copy2(bak, dest / Path(label).name)
            else:
                src_in_bak = Path(bak) / rel
                target = dest / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_in_bak, target)
            rec["preserved"] = True
        except (OSError, shutil.Error):
            pass  # flagged with preserved=False below — never fail the install
        records.append(rec)
    return records


def install_payload(repo_root, plugins_dir, payload, *, backup=True, ts=None,
                    force=False):
    """Copy each ``payload`` entry from ``repo_root`` into ``plugins_dir``.

    ``payload`` is a list of names (dirs or files) relative to the repo root.
    Entries listed in ``PAYLOAD_EXTRA_DESTS`` are ALSO copied to extra
    plugins_dir-relative destinations (a staging path that Hermes' plugin
    scanner cannot discover needs a second copy at a scannable location — see
    the PAYLOAD_EXTRA_DESTS comment). Returns a summary dict — installed/
    backed_up/missing/unchanged/drifted/retired; ``unchanged`` lists entries
    skipped as byte-identical (the t_76bb199c fixed point). If ``repo_root``
    and ``plugins_dir`` resolve to the same directory (the old in-place layout,
    or a clone into the runtime dir), the copy is skipped — there is nothing to
    install.

    Backups are written to the sibling ``plugins-backups/`` directory (never
    inside the scanned ``plugins_dir``) so stale copies can never shadow
    freshly-installed plugins.

    Drift guard (GAP-E-1): unless ``force`` is set, deployed files that differ
    from the incoming payload are detected by hash, preserved into
    ``plugins-backups/<entry>.drifted.bak-<ts>/`` and reported under the
    summary's ``drifted`` key. ``force=True`` skips detection entirely — the
    operator's explicit opt-in to "the payload wins, no ceremony". A clean
    (identical) deployed tree is never reported as drift, so the normal
    reinstall path stays silent.
    """
    repo_root = Path(repo_root).expanduser().resolve()
    plugins_dir = Path(plugins_dir).expanduser().resolve()

    if repo_root == plugins_dir:
        return {
            "skipped": True,
            "reason": "repo_root == plugins_dir (in-place layout); nothing to copy",
            "installed": [], "backed_up": [], "missing": [], "unchanged": [],
            "drifted": [],
            "first_run_preserved": [], "first_run": False,
            "install_record_error": None,
            "retired": [], "drift_detected": False,
            # t_82412340: the in-place layout ships nothing, so nothing is
            # emitted — the tree's own patches/hermes already IS the manifest.
            "carrier_manifest": None,
        }

    stamp = ts or datetime.now().strftime("%Y%m%d-%H%M%S")
    plugins_dir.mkdir(parents=True, exist_ok=True)

    # Sweep stale .bak-* entries out of the scanned plugins_dir (best effort).
    _sweep_old_backups(plugins_dir, _backups_dir(plugins_dir))

    installed, backed_up, missing, drifted, unchanged = [], [], [], [], []
    # Per-destination install record (see INSTALL_RECORD_FILE). None = no
    # usable record: the whole pass is the FIRST with this check.
    record = _load_install_record(plugins_dir)
    first_run_preserved = []
    record_updates = {}  # label -> {record key: sha} this pass certifies

    def _copy_into(src, dst, label):
        """One backup-then-overwrite copy (dir or file) into ``dst``."""
        if dst.exists() or dst.is_symlink():
            # Fixed point FIRST (t_76bb199c): a deployed entry whose shipped
            # content already equals the payload needs nothing — no backup
            # dir, no rmtree, no re-copy, no mtime touch. Before this check
            # the move-and-rewrite ran UNCONDITIONALLY, so every bootstrap
            # re-run wrote a fresh timestamped plugins-backups tree per
            # entry per profile home (~13k files/pass, W1) and bootstrap
            # never converged. force=True does NOT bypass this: force means
            # "the payload overwrites DRIFTED files without the ceremony",
            # not "rewrite files that are already identical" — skipping
            # destroys strictly less than force-overwriting would.
            if _deployed_matches_payload(src, dst):
                unchanged.append(label)
                # Re-certify the entry even though nothing moved: this is
                # what heals a record that never existed or lost a key.
                record_updates[label] = _payload_hashes(src, label)
                return
            # Detect BEFORE the tree moves — after the move the deployed
            # files are no longer at dst. force=True is the operator's
            # opt-in to skip detection and let the payload overwrite
            # silently.
            entry_drift, first_run = [], False
            if not force:
                if record is None:
                    # Nothing certifies this tree (an install predating the
                    # record, or a corrupt one): keep the old two-way
                    # compare's PRESERVATION, but the verdict is a
                    # first-upgrade note, not a drift accusation (rc 0).
                    entry_drift = _detect_entry_drift(src, dst)
                    first_run = True
                elif _record_covers(record, label):
                    # The record law: drift = deployed differs from what
                    # the last install WROTE. Equal-to-record but
                    # different-from-payload is a normal upgrade — silent.
                    entry_drift = _detect_entry_drift_recorded(dst, label,
                                                               record)
                else:
                    # A deployed entry this record never certified is
                    # operator-made work (a genuinely NEW payload entry has
                    # nothing deployed yet at all): the old compare's
                    # differ-from-payload verdict stays DRIFT.
                    entry_drift = _detect_entry_drift(src, dst)
            if backup:
                bak_dir = _backups_dir(plugins_dir)
                bak_dir.mkdir(parents=True, exist_ok=True)
                # Flatten path separators so nested dests (video_gen/openai_compat)
                # back up as ONE name directly inside bak_dir (the sweep +
                # prune only see direct children of bak_dir).
                bak = bak_dir / f"{label.replace('/', '__')}.bak-{stamp}"
                shutil.move(str(dst), str(bak))
                backed_up.append(bak.name)
                if entry_drift:
                    # Additional, explicitly-named preservation of exactly the
                    # files that differ (see _preserve_drifted); the whole-tree
                    # backup above is left byte-identical to its pre-guard form.
                    # First-run files are preserved IDENTICALLY — only the
                    # summary key (and the exit code) tells them apart from
                    # an operator edit; nothing is ever lost by the missing
                    # record.
                    recs = _preserve_drifted(label, stamp, entry_drift, bak,
                                             bak_dir)
                    (first_run_preserved if first_run else drifted).extend(recs)
                # Retain-limit the pile this stage creates (t_9462260b):
                # plugins-backups/ grew to 3,385 entries / 1.2 GB here.
                # Default stamped_only keeps operator-labelled bookmarks alive.
                backup_util.prune_backup_dir(bak_dir)
            elif entry_drift:
                # backup=False AND drift: the old files are about to be gone
                # with NO backup anywhere. Still detected, still flagged —
                # preserved=False records the destruction honestly.
                recs = [{"path": f"{label}/{r}" if r != _WHOLE_ENTRY else label,
                         "backup": None, "dir": None, "preserved": False}
                        for r in entry_drift]
                (first_run_preserved if first_run else drifted).extend(recs)
            if dst.is_dir() and not dst.is_symlink():
                shutil.rmtree(dst)
            elif dst.exists() or dst.is_symlink():
                dst.unlink()
        if src.is_dir():
            shutil.copytree(src, dst, ignore=_ignore, symlinks=False)
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        installed.append(label)
        record_updates[label] = _payload_hashes(src, label)

    for name in payload:
        src = repo_root / name
        if not src.exists():
            missing.append(name)
            continue
        _copy_into(src, plugins_dir / name, name)
        # Extra destinations for entries whose staging path is not scannable
        # by Hermes' plugin discovery (see PAYLOAD_EXTRA_DESTS).
        for extra in PAYLOAD_EXTRA_DESTS.get(name, ()):
            _copy_into(src, plugins_dir / extra, extra)

    # Retire deployed dirs whose payload entry was RENAMED (t_2ab0eda1).
    # Only when the replacement is actually landing in this pass — a payload
    # that does not contain the new name must not delete anything. A retired
    # dir is MOVED to plugins-backups (never rmtree'd): the stale
    # ~/.hermes/plugins/memori/ would otherwise survive a rename and keep
    # shadowing the installed memori SDK for every process with the plugins
    # dir on sys.path.
    retired = []
    retired_labels = set()
    for old, new in RETIRED_PAYLOAD.items():
        if new not in payload or new not in installed:
            continue
        dst = plugins_dir / old
        if not (dst.exists() or dst.is_symlink()):
            continue
        bak_dir = _backups_dir(plugins_dir)
        bak_dir.mkdir(parents=True, exist_ok=True)
        bak = bak_dir / f"{old}.retired.bak-{stamp}"
        n = 1
        while bak.exists():
            bak = bak_dir / f"{old}.retired.{n}.bak-{stamp}"
            n += 1
        shutil.move(str(dst), str(bak))
        retired.append(bak.name)
        retired_labels.add(old)

    # Certify this pass (see INSTALL_RECORD_FILE). Keys under a label this
    # pass touched are REPLACED wholesale — a file the new release dropped
    # loses its key with its bytes — everything else is carried forward, so
    # a targeted pass (--profile, --main-only) never forgets the entries it
    # did not run over. The write is atomic and a fixed point (no rewrite
    # of identical bytes).
    touched = set(record_updates) | retired_labels
    merged = {}
    for k, v in (record or {}).items():
        if not any(k == lbl or k.startswith(lbl + "/") for lbl in touched):
            merged[k] = v
    for upd in record_updates.values():
        merged.update(upd)
    record_error = _write_install_record(plugins_dir, merged)

    # The carrier manifest the DEPLOYED pin row reads (see
    # CARRIER_MANIFEST_DIR). Root-level, one per deployed tree — so it lands
    # once here and covers this pass's whole plugins_dir, including every
    # extra destination above. Derived from the SOURCE tree: a source with no
    # ``patches/hermes`` series emits nothing, which keeps the row's honest
    # "UNVERIFIED" posture instead of shipping an empty (i.e. false-green)
    # manifest.
    carrier_manifest = write_carrier_manifest(repo_root, plugins_dir)

    return {
        "skipped": False,
        "installed": installed,
        "backed_up": backed_up,
        "missing": missing,
        # t_76bb199c: payload entries found at the destination already
        # byte-identical (shipped-set rules). No backup, no write, no mtime
        # touch — the fixed-point evidence two re-runs match on.
        "unchanged": unchanged,
        # GAP-E-1 (record law, t_f1b0abf8): deployed files that differ from
        # what the LAST INSTALL wrote (or that it never certified) — real
        # operator work, preserved (or destroyed) by this install.
        "drifted": drifted,
        # t_f1b0abf8: files preserved on a destination with no usable
        # record. Same preservation, different meaning: these are NOT an
        # operator edit, they are what a pre-record deploy looked like on
        # the day of its first checked upgrade. Not drift, not exit 3.
        "first_run_preserved": first_run_preserved,
        "first_run": record is None,
        # Non-None = this pass could not certify what it installed; the
        # next pass will read no record and take the first-run path
        # (preserve-everything, no drift signal) until the write heals.
        "install_record_error": record_error,
        "retired": retired,
        "drift_detected": bool(drifted),
        # t_82412340: what the runtime's carrier manifest says now. A
        # non-null ``error`` means the deployed row stayed (or became)
        # manifest-blind — reported here so an install can never call it a
        # success on the strength of files that did copy.
        "carrier_manifest": carrier_manifest,
        "plugins_dir": str(plugins_dir),
    }


def drift_report(result):
    """The warning text for an install summary (BOOTSTRAP-DRIFT law,
    t_f1b0abf8) — one line per drifted path, listed ONCE no matter how many
    destinations it drifted in (``README.md (5 places)``), and only folder
    paths the preservation actually created.

    bootstrap.sh must not hand-write drift text any more: the one
    hand-written folder glob (``*.bak-*-drifted/``) named a shape that never
    existed on disk — the opposite of ``<entry>.drifted.bak-<stamp>`` — so
    the very instruction telling an operator where to look was wrong. The
    module that creates the folders is now the only one that names them.
    """
    def collect(key):
        out = list(result.get(key) or [])
        for p in (result.get("profiles") or []):
            out.extend(p.get(key) or [])
        return out

    def dirs_of(records):
        out = []
        for r in records:
            d = r.get("dir")
            if d and d not in out:
                out.append(d)
        return out

    lines = []
    drift = collect("drifted")
    if drift:
        lines.append("OPERATOR DRIFT: deployed plugin file(s) differ from "
                     "what this installer last wrote —")
        counts = {}
        for r in drift:
            counts[r["path"]] = counts.get(r["path"], 0) + 1
        items = list(counts.items())
        for path, n in items[:20]:
            lines.append(f"    - {path}" if n == 1
                         else f"    - {path} ({n} places)")
        if len(items) > 20:
            lines.append(f"    ... and {len(items) - 20} more")
        lines.append("  preserved to:")
        dirs = dirs_of(drift)
        for d in dirs[:5]:
            lines.append(f"    - {d}")
        if len(dirs) > 5:
            lines.append(f"    ... and {len(dirs) - 5} more folders")
        if any(r.get("preserved") is False for r in drift):
            lines.append("  (some files could NOT be preserved — see the "
                         "preserved flags in the summary JSON)")
        lines.append("  Restore yours from there, or re-run with --force to "
                     "accept the payload silently next time.")
    first = collect("first_run_preserved")
    if first:
        dirs = dirs_of(first)
        if dirs:
            where = ", ".join(dirs[:3])
            if len(dirs) > 3:
                where += f" (and {len(dirs) - 3} more folders)"
            lines.append("First upgrade with the drift check: previous files "
                         f"are kept in {where} — nothing to do.")
        else:
            # --no-backup + no record: nothing was kept, and the line says
            # so instead of pointing at a folder that does not exist.
            lines.append("First upgrade with the drift check: differing files "
                         "were not kept (--no-backup) — nothing to do.")
    return lines


# ── target-profile selection (t_32f97d20, operator decision option 3) ────────
# install_payload_profiles used to write into every profile home that ALREADY
# had a plugins/ dir — on this fleet that is exactly 2 of 49 (measurement doc
# docs/t_16eb73ab-profile-target-measurement.md), so 47 homes silently never
# received the payload and the t_5720ef53 doctor budget-hook row reads red for
# them. The operator decision (comment 1642 on t_16eb73ab) is an explicit
# allowlist seeded narrowest, NOT a write-to-everything default:
#
#   ~/.hscc/target_profiles.json -> {"target_profiles": ["backend-engineer", ...]}
#
# A DEDICATED file, deliberately not a key inside cluster.json:
# hscc-cluster/discovery.py::_write_cache rewrites cluster.json from a freshly
# built dict (to_cluster_json: name/gateway/workers/nasDevices only) on every
# live discovery, so any hand-added top-level key there silently evaporates —
# the operator's widening edit must not be one `hscc cluster` run away from
# vanishing (same silent-signal-loss class as the node_recovery opt-out drops,
# filed as t_7c3ec484).
#
# Semantics (pinned by tests named for each rule):
#   file ABSENT / key ABSENT -> DEFAULT_TARGET_PROFILES (the hscc-board seed)
#   ["*", ...]  -> EVERY profile home under profiles/ (option 1; the key must
#                  keep this meaning so widening stays a config edit, no code)
#   [...]       -> exactly those profile names; missing plugins/ is CREATED
#   []          -> legacy behaviour: only homes that already have plugins/
# The seed is the DEFAULT, never a wall: an operator adds or drops names by
# editing the config file (same reader convention as install_notifier_mask:
# one key, one reader, hscc_dir= seam so tests can seal ~/.hscc).
DEFAULT_TARGET_PROFILES = (
    # Derived 2026-11-03 from the hscc BOARD's own task history via the
    # sanctioned CLI — see docs/t_32f97d20-target-profiles-seed.md for the
    # exact commands and the caveat that made the board-scoped reading work:
    #   hermes kanban --board hscc stats --json   (board roster, non-archived)
    #   hermes kanban --board hscc assignees      (on_disk filter, drops ghosts)
    "architect", "backend-engineer", "coder", "default", "devops-engineer",
    "ecofire-bc-engineer", "ecofire-bc-orch", "hscc-orch", "ios-engineer",
    "qa", "reviewer", "technical-writer", "worker",
)

#: The literal that widens the allowlist to every profile home (option 1).
TARGET_ALL = "*"

#: The config key inside target_profiles.json that carries the allowlist.
TARGET_PROFILES_KEY = "target_profiles"


def hscc_dir() -> str:
    """HSCC state dir, env-resolved (never a baked ``~/.hscc``). Same shape as
    ``install_notifier_mask.hscc_dir`` / ``install_gpu_clock_cap.hscc_dir``."""
    return os.environ.get("HSCC_DIR") or os.path.expanduser("~/.hscc")


def main_profile_name(hscc_dir=None) -> str:
    """The main orchestrator's profile name, resolved through ``main_orch``.

    This module must not grow a second copy of the identity rule (audit §6
    D-A): ``hscc-roles/main_orch.py`` stays the one resolver, and its
    ``main_profile()`` reads the stored name (``~/.hscc/main-orchestrator.json``
    under ``HSCC_DIR``) with its own default. Loaded by path because
    ``hscc-roles`` is a sibling of the bootstrap dir in BOTH layouts (the repo
    and ``<plugins>/hscc-roles``), and because the first payload pass runs
    before anything is guaranteed to be importable.

    The literal fallback cannot be reached on a complete payload (the resolver
    ships in DEFAULT_PAYLOAD); it only keeps a half-deployed tree from crashing
    the copy stage, and mirrors ``main_orch.DEFAULT_NAME``.
    """
    path = Path(__file__).resolve().parent.parent / "hscc-roles" / "main_orch.py"
    try:
        spec = importlib.util.spec_from_file_location("_hscc_main_orch", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.main_profile(hscc_dir=hscc_dir)
    except (ImportError, OSError, AttributeError, TypeError):
        return "general"


def target_profiles_config(hscc_dir=None):
    """Read ``target_profiles`` from ``<hscc_dir>/target_profiles.json``.

    Returns ``{"target_profiles": <resolved>, "config_error": str}`` where the
    resolved value is one of:

    * ``None``            — legacy selection (only homes that already have a
                            ``plugins/`` dir). Returned for an explicit ``[]``.
    * ``TARGET_ALL``      — every profile home (the ``["*", ...]`` spelling).
    * ``tuple[str, ...]`` — the allowlist of profile names.

    Missing file / missing key -> ``DEFAULT_TARGET_PROFILES``. A value that is
    not a list of strings keeps the default and is NAMED in ``config_error``:
    a silently-ignored allowlist looks exactly like a working one (same rule
    install_notifier_mask applies to its own subkey). This reader owns only its
    own file — it cannot flip a sibling key in cluster.json and no sibling
    reader can flip it.
    """
    base = hscc_dir or globals()["hscc_dir"]()
    target = os.path.join(base, "target_profiles.json")
    try:
        with open(target) as fh:
            cfg = json.load(fh)
    except FileNotFoundError:
        return {"target_profiles": tuple(DEFAULT_TARGET_PROFILES),
                "config_error": ""}
    except (json.JSONDecodeError, OSError, IsADirectoryError) as e:
        return {"target_profiles": tuple(DEFAULT_TARGET_PROFILES),
                "config_error": (f"could not read {target} "
                                 f"({e.__class__.__name__}: {e}) — default "
                                 f"target_profiles seed applied")}
    if not isinstance(cfg, dict) or TARGET_PROFILES_KEY not in cfg:
        return {"target_profiles": tuple(DEFAULT_TARGET_PROFILES),
                "config_error": ""}
    raw = cfg[TARGET_PROFILES_KEY]
    if raw == []:
        return {"target_profiles": None, "config_error": ""}
    if not isinstance(raw, list) or not all(isinstance(n, str) for n in raw):
        return {"target_profiles": tuple(DEFAULT_TARGET_PROFILES),
                "config_error": (f"{target}:{TARGET_PROFILES_KEY} must be a "
                                 f"list of profile-name strings (or "
                                 f'["*"] for all); got {raw!r} — default '
                                 f"target_profiles seed applied")}
    if TARGET_ALL in raw:
        return {"target_profiles": TARGET_ALL, "config_error": ""}
    return {"target_profiles": tuple(sorted(set(raw))), "config_error": ""}


def _selected_profile_plugin_dirs(plugins_dir, targets, *, always=()):
    """Plugin dirs of the profile homes *targets* selects, with creation flags.

    ``targets``: ``None`` (legacy: only homes that already have ``plugins/``),
    ``TARGET_ALL`` (every profile home; ``plugins/`` is created when absent),
    or an iterable of profile names (only those homes; ``plugins/`` created
    when absent).

    ``always`` names are selected regardless of ``targets`` — the main
    orchestrator's home always receives the payload (t_b312580e: the config
    can narrow the roster but never starve ``<main>``). In the legacy ``None``
    mode an ``always`` home is also created when absent, because "always" is
    the whole point; every other unselected home keeps the legacy skip.
    Returns a list of ``{"profile", "plugins_dir", "created"}`` dicts sorted
    by profile name — ``created`` records whether this call is the one that
    first materialised the home's ``plugins/`` dir, which is exactly the
    "flipped from payload-less to payload" census the bootstrap diff needs
    (t_16eb73ab acceptance criterion).

    A profile NAME that has no home dir on disk is never fabricated here:
    selection iterates the homes that exist (ghosts have no home to write to —
    phase-1 measurement, set B minus A).
    """
    plugins_dir = Path(plugins_dir).expanduser().resolve()
    if plugins_dir.name != "plugins":
        return []  # not a root layout — cannot derive a profiles sibling
    profiles_dir = plugins_dir.parent / "profiles"
    if not profiles_dir.is_dir():
        return []
    allow_all = targets == TARGET_ALL
    allow = None
    if targets is not None and not allow_all:
        allow = set(targets)
    must = set(always)
    out = []
    try:
        for child in sorted(profiles_dir.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            if (allow is not None and not allow_all and child.name not in allow
                    and child.name not in must):
                continue
            pdir = child / "plugins"
            existed = pdir.is_dir()
            if not existed and targets is None and child.name not in must:
                continue  # legacy gate: unlisted homes never materialise
            out.append({"profile": child.name,
                        "plugins_dir": pdir,
                        "created": not existed})
    except OSError:
        return []
    return out


def _named_profile_plugins_dirs(plugins_dir, target_profiles=None):
    """Plugin dirs of named profiles under the same home as ``plugins_dir``
    (``<root>/profiles/<name>/plugins``), legacy selection only.

    Each Hermes profile loads its plugins and memory provider from its OWN
    ``$HERMES_HOME/plugins`` (``get_hermes_home()/plugins``), NOT the root
    ``~/.hermes/plugins``. So a payload installed only into the root home never
    reaches the running profile sessions — the exact failure that kept the
    memori_byodb fix (t_57e5b3f7) from ever taking effect for the orchestrator
    profile, which still ran the OLD buggy ``local_augmentation.py``.

    Returns [] when ``plugins_dir`` is itself profile-scoped (already inside a
    ``<root>/profiles/<name>``) or when no profiles exist, so the call is a
    no-op in those cases.

    ``target_profiles`` (t_32f97d20) is the allowlist resolution
    (``None`` legacy / ``TARGET_ALL`` / names); the default ``None`` keeps the
    historical behaviour byte-for-byte for external callers — only
    ``install_payload_profiles`` passes a resolved selection.
    """
    return [e["plugins_dir"] for e in
            _selected_profile_plugin_dirs(plugins_dir, target_profiles)]


#: Sentinel: "no explicit target_profiles passed — resolve from config".
#: A plain object() so type checkers don't read ``...`` as EllipsisType.
_UNSET = object()


def install_payload_profiles(
    repo_root, plugins_dir, payload, *, backup=True, ts=None, force=False,
    target_profiles=_UNSET, hscc_dir=None,
):
    """Install ``payload`` into the root home AND the selected named profiles'
    plugin dirs under the same home, so the runtime code is current for every
    profile that loads it. Returns the primary summary with a ``profiles``
    child list (one summary per profile plugin dir; a failing profile is
    recorded, not fatal). Each profile summary carries ``profile`` (name) and
    ``created`` (True when this install materialised that home's ``plugins/``
    dir for the first time — the payload-less-to-payload flip).

    ``target_profiles`` (t_32f97d20): left unset resolves the allowlist from
    ``<hscc_dir>/target_profiles.json`` ``target_profiles`` — see
    :func:`target_profiles_config`; an explicit value (``None`` or ``[]`` for
    legacy, ``"*"`` / ``["*"]`` for all homes, or a collection of names)
    overrides the config.
    A malformed config keeps the default seed and is reported under the
    primary summary's ``target_profiles_error`` instead of silently ignored.
    A selected profile whose ``plugins/`` dir is missing gets it created
    (``install_payload`` mkdirs at the copy stage); an unselected home is not
    written at all.

    The GAP-E-1 drift guard runs per destination: every profile plugin dir gets
    its own drift detection + preserve-to-backup (an operator patch inside
    ``profiles/<p>/plugins`` was previously overwritten with zero signal,
    GAP-E-4's second half). ``force`` applies to every destination.
    ``drift_detected`` on the returned primary summary is True when ANY
    destination (primary or profile) flagged drift, so a caller that only
    reads the primary summary still sees profile drift.

    The main orchestrator's home is ALWAYS selected (t_b312580e): the config
    can widen or narrow the roster, but a fresh install's ``<main>`` must get
    the cluster payload even when ``target_profiles.json`` is absent, names
    other profiles only, or is the legacy ``[]``. The name comes from
    :func:`main_profile_name` (``main_orch``), never a local copy.
    """
    target_error = ""
    if target_profiles is _UNSET:
        resolved = target_profiles_config(hscc_dir=hscc_dir)
        targets = resolved["target_profiles"]
        target_error = resolved["config_error"]
    elif target_profiles is None:
        targets = None
    elif isinstance(target_profiles, str):
        # "*" (or a lone name) as a bare string.
        targets = TARGET_ALL if target_profiles == TARGET_ALL else (target_profiles,)
    elif isinstance(target_profiles, (list, tuple, set, frozenset)):
        if len(target_profiles) == 0:
            # [] == legacy, same as the config spelling for it (empty allowlist).
            targets = None
        elif TARGET_ALL in target_profiles:
            targets = TARGET_ALL
        else:
            targets = tuple(target_profiles)
    else:
        raise TypeError(
            "target_profiles must be None, '*', or a collection of profile-"
            f"name strings; got {type(target_profiles).__name__}")
    primary = install_payload(repo_root, plugins_dir, payload,
                              backup=backup, ts=ts, force=force)
    profile_results = []
    main_profile = main_profile_name(hscc_dir)
    for sel in _selected_profile_plugin_dirs(plugins_dir, targets,
                                             always=(main_profile,)):
        p_dir = sel["plugins_dir"]
        try:
            summary = install_payload(repo_root, p_dir, payload,
                                      backup=backup, ts=ts, force=force)
        except Exception as exc:  # a bad profile must never sink the whole deploy
            summary = {"plugins_dir": str(p_dir),
                       "error": f"{type(exc).__name__}: {exc}"}
        summary["profile"] = sel["profile"]
        summary["created"] = sel["created"]
        profile_results.append(summary)
    primary["profiles"] = profile_results
    if target_error:
        primary["target_profiles_error"] = target_error
    if any(r.get("drift_detected") for r in profile_results):
        primary["drift_detected"] = True
    return primary


#: The payload pair the memori curation registration gate needs in ONE home
#: (t_75175f60): ``memori_byodb`` carries the gate, and the gate resolves
#: <main> through the SIBLING ``hscc-roles/main_orch.py`` — the same
#: reach-don't-copy loader shape the cluster plugin uses. A main home whose
#: tree lacks either dir can never answer the gate as main, so the curation
#: tools silently never register there. This is the wiring a bootstrap pass
#: installs AND verifies; it never widens a payload or touches another home.
CURATION_REQUIRED_DIRS = ("memori_byodb", "hscc-roles")


def memori_curation_wiring(main_plugins_dir):
    """Does ``<main>``'s plugin tree carry the curation pair as siblings?

    A READ check on the tree a pass just wrote (or any tree, given a path).
    Returns ``{"required", "present", "ok"}`` — never mutates, never
    resolves ``~`` on its own: the caller passes the path.
    """
    pdir = Path(main_plugins_dir)
    present = {name: (pdir / name).is_dir() for name in CURATION_REQUIRED_DIRS}
    return {"required": list(CURATION_REQUIRED_DIRS), "present": present,
            "ok": all(present.values())}


def install_main_payload(
    repo_root, plugins_dir, payload, *, backup=True, ts=None, force=False,
    hscc_dir=None,
):
    """Install ``payload`` into the main orchestrator's profile home only.

    ``bootstrap.sh`` has to copy the payload BEFORE role provisioning (every
    later stage runs the installed ``hscc-roles/hscc.py``), so the first pass
    cannot reach a main profile that ``generate``/``orch-all`` create after
    it. This is the second, targeted pass the payload stage runs once the
    profile exists (t_b312580e: a fresh install left ``<main>`` with zero hscc
    plugins while only ``target_profiles.json = ["*"]`` saved the live fleet).

    Returns the same summary shape as :func:`install_payload` with
    ``profile`` set. A missing main profile home is a recorded no-op — this
    function never fabricates a profile; creation belongs to hscc-roles.
    """
    main = main_profile_name(hscc_dir)
    plugins_dir = Path(plugins_dir).expanduser().resolve()
    if plugins_dir.name != "plugins":
        return {"skipped": True, "profile": main, "plugins_dir": str(plugins_dir),
                "reason": "not a root layout — cannot derive a profiles sibling",
                "installed": [], "backed_up": [], "missing": [], "unchanged": [],
                "drifted": [],
                "first_run_preserved": [], "first_run": False,
                "install_record_error": None,
                "retired": [], "drift_detected": False}
    pdir = plugins_dir.parent / "profiles" / main / "plugins"
    if not pdir.parent.is_dir():
        return {"skipped": True, "profile": main, "plugins_dir": str(pdir),
                "reason": f"main profile home {pdir.parent} does not exist yet",
                "installed": [], "backed_up": [], "missing": [], "unchanged": [],
                "drifted": [],
                "first_run_preserved": [], "first_run": False,
                "install_record_error": None,
                "retired": [], "drift_detected": False}
    created = not pdir.is_dir()
    summary = install_payload(repo_root, pdir, payload,
                              backup=backup, ts=ts, force=force)
    summary["profile"] = main
    summary["created"] = created
    # The pass that installs the main's toolset also PROVES the curation
    # pair it just delivered (see :data:`CURATION_REQUIRED_DIRS`).
    summary["curation"] = memori_curation_wiring(pdir)
    return summary


# Default payload: everything the runtime needs (scope B — full sibling layout
# so install/ walk-ups and SCRIPT_DIR resolution keep working).
DEFAULT_PAYLOAD = [
    "hscc-cluster", "hscc-commands", "hscc-roles", "hscc-skills",
    "hscc_daemon", "hscc-bootstrap", "sparkrun-hermes",
    # hscc-project is the relocated flightdeck; `hscc project ...` (in
    # hscc_daemon/hscc.py:_handle_project) imports it as a SIBLING of
    # hscc_daemon, so it must deploy alongside it or the verb breaks.
    "hscc-project",
    # hscc-api ships the `hscc api ...` HTTP server (hscc_daemon/hscc.py:
    # _handle_api). Its server imports the cluster/project plugins as siblings
    # at runtime, so it must deploy alongside them or the installed `hscc api`
    # verb fails with 'package not found' — the same gap that bit hscc-project.
    "hscc-api",
    # NOT "memori": a top-level package with the SDK's import name shadows the
    # installed memori SDK for any process that puts this repo root or the
    # plugins dir on sys.path (t_2ab0eda1). RETIRED_PAYLOAD below moves the
    # stale deployed dir aside.
    "memori_cloud", "memori_byodb",
    "install", "docs", "assets", "configs",
    # Hermes provider plugins the fleet ships (media enablement, t_ec488ce3).
    # Staged under install/ alongside the bundled skills; PAYLOAD_EXTRA_DESTS
    # additionally deploys it at the category level
    # <plugins>/video_gen/openai_compat/ so Hermes' one-category-level scan
    # discovers it under key "video_gen/openai_compat" — the key
    # plugins.enabled must carry.
    "install/hscc-plugins/video_gen/openai_compat",
    "README.md", "CHANGELOG.md", "LICENSE", "requirements.txt", "VERSION",
]

#: Deployed dirs whose payload entry was RENAMED: old deployed name -> the new
#: payload entry that replaces it. install_payload only ever touches the
#: destination of an entry it is installing, so without this map a renamed
#: plugin survives side-by-side with its replacement. ``memori`` is the case
#: that matters: its generic package name shadows the installed memori SDK for
#: every process with the plugins dir on sys.path (t_2ab0eda1), so leaving it
#: deployed would keep the original bug alive on every host that ever ran the
#: old payload. Retirement moves (never deletes) the stale dir to
#: ``plugins-backups/<old>.retired.bak-<stamp>`` and only runs when the
#: replacement is installed in the same pass.
RETIRED_PAYLOAD = {
    "memori": "memori_cloud",
}


if __name__ == "__main__":
    import json
    import sys

    ap = argparse.ArgumentParser(
        allow_abbrev=False,
        description="Copy the repo payload into the deployed plugins directory.")
    ap.add_argument("--no-backup", action="store_true",
                    help="overwrite without preserving deployed files first")
    # Operator opt-in: overwrite drifted deployed files without the
    # preserve-and-flag ceremony (mirrors bootstrap.sh --force).
    ap.add_argument("--force", action="store_true",
                    help="overwrite drifted deployed files without the flag")
    ap.add_argument("--main-only", action="store_true",
                    help="install into the main orchestrator's profile home "
                         "only (the post-provisioning pass; no-op when the "
                         "profile does not exist yet)")
    # t_20559af9: a profile created OUTSIDE bootstrap (``flightdeck project
    # new`` making <name>-orch) otherwise keeps a payload-less plugins/ dir —
    # the fan-out only ever ran over homes that existed at bootstrap time.
    # This targets the SAME DEFAULT_PAYLOAD at ONE named profile home
    # (<root>/profiles/<NAME>/plugins), so a new profile gets exactly the set
    # bootstrap fans per profile — no cherry-picking, same drift guard.
    ap.add_argument("--profile", metavar="NAME",
                    help="install into the named profile's plugins dir "
                         "(<root>/profiles/NAME/plugins) only; creates it "
                         "when absent")
    ap.add_argument("--hermes-home", metavar="DIR",
                    help="the Hermes ROOT home whose plugins/ + profiles/ "
                         "this pass targets (default: ~/.hermes)")
    ap.add_argument("--check-curation", action="store_true",
                    help="read-only: report whether the main orchestrator's "
                         "plugin tree carries the memori curation pair "
                         "(memori_byodb + hscc-roles as siblings); exit 4 "
                         "when either is missing")
    # BOOTSTRAP-DRIFT (t_f1b0abf8): bootstrap.sh renders its drift warning
    # ONLY through this verb, so every folder it names is a folder the
    # preservation actually created (the old hand-written
    # ``*.bak-*-drifted/`` glob never matched any real name).
    ap.add_argument("--report-drift", action="store_true",
                    help="print-only: read an install summary JSON from "
                         "STDIN and print its operator-drift / first-"
                         "upgrade lines; never installs, always exits 0")
    ns = ap.parse_args()

    if ns.report_drift:
        try:
            summary = json.load(sys.stdin)
        except ValueError:
            print("install summary unreadable — no drift report",
                  file=sys.stderr)
            sys.exit(0)
        for line in drift_report(summary if isinstance(summary, dict) else {}):
            print(line)
        sys.exit(0)

    boot_dir = Path(__file__).resolve().parent
    repo_root = os.environ.get("REPO_ROOT") or str(boot_dir.parent)
    plugins_dir = os.environ.get("PLUGINS") or os.path.expanduser("~/.hermes/plugins")
    if ns.hermes_home:
        plugins_dir = os.path.join(os.path.expanduser(ns.hermes_home), "plugins")
    if ns.profile:
        if ns.main_only:
            print("--profile and --main-only are mutually exclusive",
                  file=sys.stderr)
            sys.exit(2)
        name = ns.profile
        if os.sep in name or (os.altsep and os.altsep in name) or name in ("", ".", ".."):
            print(f"--profile: not a profile name: {name!r}", file=sys.stderr)
            sys.exit(2)
        if Path(plugins_dir).name != "plugins":
            print(f"--profile: plugins dir {plugins_dir} is not a plugins root",
                  file=sys.stderr)
            sys.exit(2)
        # install_payload mkdirs the destination; a fresh profile home gets the
        # full DEFAULT_PAYLOAD exactly as bootstrap's per-profile fan installs it.
        p_dir = Path(plugins_dir).parent / "profiles" / name / "plugins"
        result = install_payload(repo_root, p_dir, DEFAULT_PAYLOAD,
                                 backup=not ns.no_backup, force=ns.force)
        result["profile"] = name
        print(json.dumps(result, indent=2))
        if result.get("drift_detected"):
            sys.exit(3)
        sys.exit(0)
    if ns.check_curation:
        main = main_profile_name()
        pdir = (Path(plugins_dir).expanduser().parent
                / "profiles" / main / "plugins")
        result = memori_curation_wiring(pdir)
        result["profile"] = main
        result["plugins_dir"] = str(pdir)
        print(json.dumps(result, indent=2))
        sys.exit(0 if result["ok"] else 4)
    if ns.main_only:
        result = install_main_payload(repo_root, plugins_dir, DEFAULT_PAYLOAD,
                                      backup=not ns.no_backup, force=ns.force)
    else:
        result = install_payload_profiles(repo_root, plugins_dir, DEFAULT_PAYLOAD,
                                          backup=not ns.no_backup, force=ns.force)
    print(json.dumps(result, indent=2))
    # Non-zero exit when drift was flagged and not forced: bootstrap turns this
    # into a loud operator warning without failing the install (the copy and
    # the fresh payload already succeeded).
    if result.get("drift_detected"):
        sys.exit(3)
