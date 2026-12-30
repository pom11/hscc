"""Reapply HSCC's curated upstream patches onto official hermes/sparkrun.

HSCC runs official upstream + a small captured delta (see ../patches/MANIFEST.md).
This script applies (or dry-run checks) the `git format-patch` artifacts onto a
target checkout, so updating = pull upstream + rerun this, instead of
maintaining a fork.

Usage:
  apply_patches.py --check                       # dry-run all sets
  apply_patches.py --target <dir> --set hermes   # apply hermes patches
  apply_patches.py --target <dir> --set sparkrun # apply sparkrun patches

The `--check` default for the hermes set resolves the `hermes-agent` checkout
through the shared homes ladder (`hscc_daemon.hermes_python.hermes_agent_dir`),
NOT through a `$HERMES_HOME/hermes-agent` join: Hermes exports HERMES_HOME as
`<root>/profiles/<name>` for every profile session, so the raw join resolved a
path that cannot exist in the fleet's normal run mode. `--check` then reported
the checkout "not found", `bootstrap.sh` misread that as "already patched /
upstream drifted" and skipped the `--target` apply — the hermes patch set
silently never landed (t_8579fba4). The chosen candidate is printed as
`target` in the JSON so the resolution is auditable.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from email.header import decode_header
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PATCH_DIR = REPO_ROOT / "patches"
SETS = {"hermes": PATCH_DIR / "hermes", "sparkrun": PATCH_DIR / "sparkrun"}
#: Conventional checkout dir for the sparkrun set (root-level, not Hermes-owned).
SPARKRUN_DIR = Path(os.path.expanduser("~/sparkrun"))


#: Checkouts a set may legitimately have NO target for. `bootstrap.sh` only
#: applies the sparkrun set when `~/sparkrun` exists, so an absent sparkrun
#: checkout is a normal machine state, not a fault — the fleet-wide `--check`
#: must not be structurally red on it (AUDIT t_e154cfd7 BD-2: a gate that can
#: never go green gets greenlit, which is worse than no gate).
#: The hermes set is NOT optional by construction: `bootstrap.sh:808` fails the
#: whole stage when the homes ladder finds no checkout, and t_8579fba4 is
#: precisely the incident where "no runtime here" was allowed to read as
#: "already patched".
OPTIONAL_CHECK_TARGETS = frozenset({"sparkrun"})

#: Fallback identity of the 0021 dispatch-gate carrier COMMIT, for the one
#: situation the patch FILE cannot answer: an installed payload (the
#: `~/.hermes/plugins` fan-out) ships no `patches/` folder, so
#: `_repo_root()/patches/hermes` is empty and a doctor row that reads only
#: files used to claim the gate "is not shipped here" on a machine whose
#: runtime carried it (MEASURED t_4d99f345 on the 2.24.0 brew install:
#: `no 0021-* carrier patch file in ~/.hermes/plugins/patches/hermes`).
#: The row falls back to the RUNNING Hermes checkout's own history and says
#: "one-writer lock NOT active" or active — never a shipping claim.
#:
#: Drift law: the shipped patch FILE is still the source of truth; only a
#: payload without one ever uses this. The suite pins this literal against
#: `patch_subject(patches/hermes/0021-*.patch)` (tests/test_apply_patches.py),
#: so a subject reword fails the suite instead of silently blinding a
#: doctor row. The prefix stops before the em-dash on purpose: `_already_applied`
#: matches by prefix, and a prefix with no non-ASCII byte cannot diverge
#: between this literal and a checkout's `git log --format=%s` rendering.
#: (0020's subject is exactly the folded/encoded shape that warning names.)
CARRIER_0021_SUBJECT = "feat(kanban): generic dispatch gate"


def list_patches(set_name: str) -> list[Path]:
    d = SETS.get(set_name)
    if not d or not d.is_dir():
        return []
    return sorted(d.glob("*.patch"))


def patch_subject(patch: Path) -> str | None:
    """The ``Subject:`` line of one ``git format-patch`` artifact, prefix
    stripped and RFC2047-decoded.

    ``git am`` keeps a patch's subject as the commit subject verbatim, so this
    string is what ``git log --format=%s`` must show once the patch is applied.
    Mail headers fold: a long subject continues on indented lines until the
    first non-indented one, so the continuation lines are joined before the
    optional ``[PATCH n/N]`` prefix is stripped.

    Then encoded-words are decoded: ``git am`` (mailinfo) renders a
    MIME-encoded Subject as its decoded text in the commit, so a non-ASCII
    carrier subject — 0020's em-dash — must decode to the SAME string here or
    ``_already_applied`` never matches and a second pass re-``git am``'s the
    patch and dies (t_4868e44a). ``email.header.decode_header`` drops the
    whitespace between adjacent encoded-words exactly like git's rfc2047.c,
    so a subject split across folds decodes identically on both sides.
    """
    lines = patch.read_text(errors="replace").splitlines()
    try:
        i = next(i for i, line in enumerate(lines) if line.startswith("Subject:"))
    except StopIteration:
        return None
    parts = [lines[i][len("Subject:"):].strip()]
    j = i + 1
    while j < len(lines) and lines[j][:1] in (" ", "\t"):
        parts.append(lines[j].strip())
        j += 1
    subject = " ".join(p for p in parts if p)
    # strip() FIRST: the \s* of the prefix pattern has to eat the space
    # after "Subject:" before the optional [PATCH…] group can match.
    subject = re.sub(r"^\[PATCH[^\]]*\]\s*", "", subject.strip()).strip()
    return _decode_encoded_words(subject)


def _decode_encoded_words(value: str) -> str:
    """Decode RFC2047 encoded-words (``=?charset?Bb?…?=``) in a header value.

    A plain ASCII subject passes through untouched (decode_header returns it
    as one un-charset'd chunk). Anything the decoder itself cannot chew is
    returned raw and un-decoded: a wrong-but-stable derivation degrades to
    the pre-fix behaviour for that patch, it never crashes the pass.
    """
    try:
        chunks = decode_header(value)
    except Exception:
        return value
    out = []
    for text, charset in chunks:
        if isinstance(text, bytes):
            try:
                out.append(text.decode(charset or "ascii", errors="replace"))
            except LookupError:  # unknown charset token
                out.append(text.decode("utf-8", errors="replace"))
        else:
            out.append(text)
    return "".join(out)


def patch_subjects(patches_dir: Path) -> list[str]:
    """The derived subject of every carrier patch in a directory (None dropped).

    ONE derivation shared with the verifying side:
    ``doctor_hermes_runtime.check_runtime_pin`` decides the ``hermes runtime
    pin`` row is green by matching these subjects in the runtime history, and
    :func:`apply_set` below decides "already applied, skip" by the SAME
    predicate. Two derivations would drift, and a drift means the writer
    skips a patch the verifier still calls missing (or the reverse).

    A directory with no ``.patch`` files falls back to the emitted manifest
    (:func:`read_emitted_subjects`), because the ONE tree that legitimately
    has the manifest and no patch bodies is the installed payload (see
    :data:`CARRIER_SUBJECTS_MANIFEST`). The fallback is a READ of a derived
    file, never an independent derivation: the installer wrote exactly this
    function's output.
    """
    patches_dir = Path(patches_dir)
    subjects = [s for s in (patch_subject(p) for p in sorted(patches_dir.glob("*.patch")))
                if s]
    return subjects or read_emitted_subjects(patches_dir)


#: ── the carrier manifest for a payload with no patch bodies (t_82412340) ───
#: The deployed tree (the ``~/.hermes/plugins`` fan-out) ships
#: ``hscc-bootstrap/runtime-versions.json`` — so the runtime-pin row HAS the
#: pinned tag — and ships no ``patches/`` at all, so it had no manifest: with
#: only :data:`CARRIER_0021_SUBJECT` to go on it could check one carrier, and
#: the "a commit above the pin is not a carrier patch" face had to be skipped
#: there. ``install_payload.write_carrier_manifest`` now emits the derived
#: subject list at exactly this name, in this directory, so the deployed row
#: reads the same series a checkout has.
CARRIER_SUBJECTS_MANIFEST = "subjects.txt"


def emitted_manifest_path(patches_dir: Path) -> Path:
    """Where the derived manifest lives beside a carrier directory."""
    return Path(patches_dir) / CARRIER_SUBJECTS_MANIFEST


def read_emitted_subjects(patches_dir: Path) -> list[str]:
    """The installer-emitted subject list, or ``[]``.

    ``[]`` covers "this tree has no manifest" — the honest state that keeps
    the runtime-pin row's green-with-count posture. A manifest that exists
    but cannot be read RAISES rather than returning ``[]``: an unreadable
    manifest must never be mistaken for a verified empty carrier series,
    which would read as "zero carriers, nothing foreign above the pin".
    """
    path = emitted_manifest_path(patches_dir)
    if not path.is_file():
        return []
    return [line.strip() for line in path.read_text().splitlines()
            if line.strip()]


def _history_subjects(target: Path) -> list[str] | None:
    """Every commit subject in the target checkout, or None if git refused.

    None is a fault, never an empty list: 'cannot read history' must not read
    as 'nothing applied' — the caller then fails loud instead of re-am-ing a
    stack onto a tree that already carries it.
    """
    r = _git(target, "log", "--format=%s")
    if r.returncode != 0:
        return None
    return [line.strip() for line in r.stdout.splitlines() if line.strip()]


def _already_applied(subject: str | None, present: list[str]) -> bool:
    """Prefix match, the doctor row's rule verbatim.

    ``git am`` re-flows long patch subjects when it writes the commit, so
    equality is not stable across wrap width; a prefix match is sound because
    the carrier subjects are distinct by construction (numbered patch series).
    """
    if not subject:
        return False
    return any(c.startswith(subject) for c in present)


def _git(target: Path, *args, timeout=60) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(target), *args],
                          capture_output=True, text=True, timeout=timeout)


def apply_set(set_name: str, target: Path, *, check: bool) -> dict:
    """Apply (or --check) a patch set onto target. Returns a result dict.

    A patch whose subject already sits in the target's history is ALREADY
    APPLIED — it is skipped, in both modes. This is what makes the carrier
    set re-appliable at all: before this rule a once-patched checkout failed
    `git apply --check` on 0001 (the change is already in the tree),
    bootstrap.sh read the resulting ok:false as "upstream drifted" and
    skipped the apply stage, and no NEW carrier patch could ever land again
    — the exact way 0014 stayed missing from the live runtime while sitting
    in this set since #1028 (RT-6, t_d5c598c1). The skip predicate is
    :func:`_already_applied`, the same subject-prefix law
    doctor_hermes_runtime.check_runtime_pin uses to call the row green, so
    the writer can never skip a patch the verifier still calls missing.

    check=True uses `git apply --check` (no mutation) for the NOT-yet-applied
    patches and reports which would fail; an already-applied patch counts as
    ok (``"already": true``) — a fully-patched checkout must report
    ok:true so bootstrap.sh proceeds (and simply skips everything).
    check=False commits the missing patches via `git am` (preserves author/
    message); on failure it aborts the am and reports the offending patch.
    A patch that is neither in history nor cleanly applicable is real drift
    and fails loud — the skip rule never masks drift."""
    patch_dir = SETS.get(set_name)
    if not patch_dir:
        return {"ok": False, "set": set_name, "mode": "check",
                "error": f"unknown patch set: {set_name!r}"}
    if not patch_dir.is_dir():
        # A MISSING patch directory is an environment/repo fault, never the same
        # as a legitimately-empty set. Reporting ok:true here is a silent-failure
        # footgun: bootstrap.sh:236-241 greps for '"ok": true' then applies and
        # prints 'hermes patches applied' — a fresh checkout would silently never
        # receive the kanban review/resume patches. Fail loud instead.
        return {"ok": False, "set": set_name, "mode": "check",
                "error": f"patch directory not found: {patch_dir}"}
    patches = list_patches(set_name)
    if not patches:
        # Intentionally empty patch set (patches landed upstream) — quiet
        # success, and a NAMED one: an apply run of an empty set applied
        # nothing, and saying so is what stops a caller rendering it
        # "applied" (BD-3). Reachable only because an intentionally-empty
        # set carries a tracked marker — see patches/sparkrun/.gitkeep (BD-1).
        return {"ok": True, "set": set_name,
                "mode": "check" if check else "apply",
                "status": "empty set — nothing to apply (patches landed upstream)",
                "patches": []}
    # A normal checkout has a .git dir; a worktree/submodule has a .git file.
    if not (target / ".git").exists():
        return {"ok": False, "set": set_name, "error": f"{target} is not a git checkout"}

    present = _history_subjects(target)
    if present is None:
        return {"ok": False, "set": set_name,
                "error": f"cannot read commit history of {target} — refusing to "
                         "judge 'already applied' blind (git log failed)"}

    results = []
    if check:
        for p in patches:
            if _already_applied(patch_subject(p), present):
                results.append({"patch": p.name, "applies": True, "already": True})
                continue
            r = _git(target, "apply", "--check", str(p))
            ok = r.returncode == 0
            results.append({"patch": p.name, "applies": ok,
                            "error": (r.stderr.strip() or None) if not ok else None})
        all_ok = all(x["applies"] for x in results)
        return {"ok": all_ok, "set": set_name, "mode": "check", "patches": results}

    # apply for real via git am (preserves author/message); abort cleanly on fail
    applied_count = 0
    for p in patches:
        if _already_applied(patch_subject(p), present):
            results.append({"patch": p.name, "applied": True, "skipped": "already in history"})
            continue
        r = _git(target, "am", str(p))
        if r.returncode != 0:
            _git(target, "am", "--abort")
            results.append({"patch": p.name, "applied": False,
                            "error": (r.stderr or r.stdout).strip()})
            return {"ok": False, "set": set_name, "mode": "apply",
                    "applied_count": applied_count, "failed_on": p.name,
                    "patches": results}
        applied_count += 1
        results.append({"patch": p.name, "applied": True})
    return {"ok": True, "set": set_name, "mode": "apply",
            # The no-op must be REPORTED, not merely inferable from a count a
            # caller that discards this JSON never reads: bootstrap.sh used to
            # print 'applied' over a zero-apply re-install, erasing the only
            # visible signal that the carrier was ALREADY there — the exact
            # hiding place the 0014 incident used (BD-3).
            "status": ("applied" if applied_count
                       else "already applied (skipped)"),
            "applied_count": applied_count, "patches": results}


def explain_failure(res: dict) -> list[str]:
    """Human-readable reason(s) for a non-ok apply_set result.

    The stdout JSON is the machine contract; these lines are the EVIDENCE an
    operator reads when that JSON says false — and they exist nowhere else.
    A caller that silences stderr and greps stdout for '"ok": true' can tell
    that the check failed but never WHY, which is how one warn ("already
    patched, or upstream drifted") became the catch-all that hid a resolver
    bug (t_8579fba4) and a write-once apply (RT-6, t_d5c598c1). Since RT-6 an
    already-patched checkout checks GREEN, so a failure can only be a FAULT
    (unknown set, missing patch dir, non-git target, unreadable history) or
    real DRIFT (a named patch does not apply against current upstream) —
    two different facts, and the caller must say which. One line per named
    cause; nothing invented when no cause was named.
    """
    if res.get("ok"):
        return []
    lines = []
    if res.get("error"):
        lines.append(f"fault: {res['error']}")
    for x in res.get("patches") or []:
        if x.get("applies") is False or x.get("applied") is False:
            name = x.get("patch", "?")
            verb = ("does not apply against current upstream"
                    if "applies" in x else "failed to apply")
            lines.append(f"{name} {verb}: "
                         f"{x.get('error') or 'git reported no reason'}")
    if not lines:
        lines.append("failure reported with no named cause — re-run the "
                     "--check and read its full output")
    return lines


def _load_hermes_python():
    """Import ``hscc_daemon/hermes_python.py`` for the runtime-checkout ladder.

    Deferred + guarded, same pattern as ``ensure_review_feature._load_hermes_python``:
    the resolution rule lives with the shared ladder (t_314eb13c) so this script
    cannot drift from how the rest of HSCC finds the Hermes install. Returns the
    module, or None when hscc_daemon is not deployed next to this plugin (a
    bootstrap-only install), in which case :func:`_fallback_agent_dirs` covers us.
    """
    try:
        from hscc_daemon import hermes_python
        return hermes_python
    except Exception:
        pass
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    try:
        from hscc_daemon import hermes_python
        return hermes_python
    except Exception:
        return None


def _fallback_agent_dirs(env=None, *, home=None) -> list[str]:
    """Candidate ``hermes-agent`` checkouts when ``hscc_daemon`` is unavailable.

    Deliberately the SAME three steps as ``hermes_python.hermes_homes`` —
    exported ``$HERMES_HOME``, its ``profiles/`` grandparent, then
    ``~/.hermes`` — because a shorter list here is exactly the bug being fixed:
    any resolver that looks only at the exported home reports "no checkout" from
    every profile session. ``test_ladder_drift`` pins the two against each other.
    """
    env = os.environ if env is None else env
    home = home or os.path.expanduser("~")
    homes: list[str] = []

    def _push(path):
        if not path:
            return
        path = os.path.expanduser(str(path))
        if path not in homes:
            homes.append(path)

    _push(env.get("HERMES_HOME", "").strip())
    if homes:
        parent = os.path.dirname(homes[0])
        if parent and os.path.basename(parent) == "profiles":
            _push(os.path.dirname(parent))
    _push(os.path.join(os.path.expanduser(str(home)), ".hermes"))
    return [os.path.join(h, "hermes-agent") for h in homes]


def agent_dir_candidates(env=None, *, home=None) -> list[str]:
    """Candidate ``hermes-agent`` checkout paths, in the order they are tried.

    Shared-module ladder when available, :func:`_fallback_agent_dirs` otherwise.
    Non-existent candidates are kept so callers can report what was ruled out.
    """
    hp = _load_hermes_python()
    if hp is not None:
        return hp.agent_dir_candidates(env, home=home)
    return _fallback_agent_dirs(env, home=home)


def resolve_agent_dir(env=None, *, home=None) -> tuple[str | None, str]:
    """Resolve the hermes-agent checkout for the --check default.

    Returns ``(path_or_None, searched_detail)`` — same contract as
    ``ensure_review_feature.resolve_hermes_dir``. ``None`` means no candidate
    exists anywhere searched: the caller must report that as "no runtime here",
    never let it read as "already patched" (t_8579fba4).
    """
    cands = agent_dir_candidates(env, home=home)
    for cand in cands:
        try:
            if os.path.isdir(cand):
                return cand, ""
        except OSError:  # pragma: no cover - unreadable path is not a hit
            continue
    return None, ", ".join(cands) or "no candidate paths"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Reapply HSCC upstream patches.")
    ap.add_argument("--check", action="store_true", help="dry-run (git apply --check)")
    ap.add_argument("--target", help="path to the upstream checkout")
    ap.add_argument("--set", dest="set_name", choices=list(SETS),
                    help="which patch set (default: all in --check)")
    args = ap.parse_args(argv)

    import json
    if args.check and not args.target:
        # check all sets against their conventional locations. The hermes
        # checkout comes from the shared homes ladder, NOT a $HERMES_HOME join
        # (raw join = "not found" from every profile session = the apply step
        # skipped forever; see the module docstring). Each set's resolved target
        # is echoed in the JSON so a caller can audit which candidate won.
        hermes_dir, searched = resolve_agent_dir()
        targets = {"hermes": Path(hermes_dir) if hermes_dir else None,
                   "sparkrun": SPARKRUN_DIR}
        out = {}
        for name, tgt in targets.items():
            if tgt is None:
                out[name] = {"ok": False,
                             "error": f"hermes-agent checkout not found (looked: {searched})"}
                continue
            if not tgt.is_dir():
                # An absent checkout is only a no-op for an OPTIONAL set (see
                # OPTIONAL_CHECK_TARGETS); anything else stays the named fault
                # that keeps a target-less apply from reading as success.
                if name in OPTIONAL_CHECK_TARGETS:
                    out[name] = {"ok": True, "set": name, "mode": "check",
                                 "patches": [], "target": str(tgt),
                                 "skipped": f"{tgt} not present — optional checkout"}
                else:
                    out[name] = {"ok": False, "target": str(tgt),
                                 "error": f"{tgt} not found"}
                continue
            res = apply_set(name, tgt, check=True)
            res["target"] = str(tgt)
            out[name] = res
        print(json.dumps(out, indent=2))
        # Human reasons go to stderr next to the machine JSON, so a caller
        # that captures stdout separately still gets the EVIDENCE (RT-6b).
        for _name, _v in out.items():
            for _line in explain_failure(_v):
                print(f"apply_patches [{_name}]: {_line}", file=sys.stderr)
        return 0 if all(v.get("ok") for v in out.values()) else 1

    if not args.target or not args.set_name:
        ap.error("--target and --set are required unless using --check alone")
    res = apply_set(args.set_name, Path(os.path.expanduser(args.target)), check=args.check)
    print(json.dumps(res, indent=2))
    for _line in explain_failure(res):
        print(f"apply_patches: {_line}", file=sys.stderr)
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
