"""Runtime-pin / memori / gateway-plist doctor rows (t_ca46414d).

Three READ-ONLY checks over the shared Hermes runtime, each one doctor row:

1. ``hermes runtime pin`` — the checkout at ``~/.hermes/hermes-agent`` sits on
   the upstream tag HSCC pins in ``runtime-versions.json``, and EVERY carrier
   patch subject from ``patches/hermes/*.patch`` is in the commit history above
   that tag. The 1.0.2 cutover (docs/RELEASE-PLAN-hermes-1.0-deps.md) makes the
   carrier the whole difference between a working fleet and cards that silently
   die in ``ready``; a checkout that drifted half-way back to pristine upstream
   looks fine to every other row.
2. ``memori SDK in every env`` — ``import memori.embeddings`` probes EVERY
   managed env (``<home>/installs/*/environments/*/venv``) AND the runtime
   venv ``<root>/hermes-agent/venv``. The 2.5 lesson:
   ``ensure_memori_sdk.environments()`` globs only the managed installs, so a
   runtime-venv reinstall silently drops the SDK and the memori provider dies
   for every session the runtime venv serves — with no other row noticing.
3. ``gateway plist HSCC env block`` — ``~/Library/LaunchAgents/ai.hermes.
   gateway.plist`` still carries the HSCC env keys the bootstrap writes (the
   dispatch caps + the memori augment pair). A rebuild of the gateway job
   (the 1.0.2 cutover rebuilds exactly this job) that does not re-apply the
   block loses them silently — launchd starts the gateway fine, the caps just
   revert to hermes' defaults.

Fence: the default targets are the operator's live runtime, interpreters, and
``~/Library/LaunchAgents``, so under pytest (or any process a pytest process
spawned — ``doctor_rows.under_pytest``) every check REFUSES unless its probes
are injected. Nothing here ever writes: reads only, ``~/.hermes`` included.
"""

from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional

import doctor_rows

#: Marker comment the release bumps alongside a runtime cutover; see
#: ``_read_runtime_pin`` for the two facts it guards.
RUNTIME_VERSIONS_FILE = "runtime-versions.json"

#: The dependency key whose ``tag`` is the pinned upstream Hermes tag.
HERMES_DEP_KEY = "hermes-agent"

CHECK_NAME_PIN = "hermes runtime pin (pinned tag + carrier patches)"
CHECK_NAME_MEMORI = "memori SDK in every env (managed installs + runtime venv)"
CHECK_NAME_PLIST = "gateway plist HSCC env block (caps + memori augment)"
#: t_2b16f873: the fourth gate over the SAME plist, a different question.
#: ``gateway plist HSCC env block`` asks whether OUR keys survived; this row
#: asks whether HERMES will accept the job at all — a worker's
#: ``connect_gateway`` refuses the whole connect with
#: ``service_identity_unverified`` while ``HERMES_SUPERVISED_CHILD`` is unset
#: or the command carries a flag outside the verifier's allow-set (the
#: restart window is when no ready owner hides it; parent t_dfaa5a75).
#: DETECT-ONLY by card ruling: the repair belongs to
#: ``ensure_gateway_plist.py --apply``, never to a doctor pass.
CHECK_NAME_IDENTITY = ("gateway plist Hermes service identity "
                       "(supervised child + argv)")

#: The HSCC env keys the bootstrap writes into the gateway plist. Written once,
#: here; the plist row and any future writer both read this tuple.
GATEWAY_HSCC_ENV_KEYS = (
    "HSCC_MAX_IN_PROGRESS",
    "HSCC_MAX_IN_PROGRESS_PER_PROFILE",
    "HSCC_MEMORI_AUGMENT_URL",
    "HSCC_MEMORI_AUGMENT_MODEL",
)

#: One launchd label, spelled once (same value gateway_liveness/gateway_restart
#: use for the gateway job).
GATEWAY_LAUNCHD_LABEL = "ai.hermes.gateway"

#: The probe that says an interpreter carries the SDK — the exact program
#: ``ensure_memori_sdk.has_sdk`` runs, repeated here ONLY because this row
#: covers an env that one's glob never visits (the runtime venv); the
#: 2.5-cutover regression is precisely that gap.
MEMORI_PROBE = "import memori.embeddings"

Runner = Callable[[list], object]


def _default_home() -> Path:
    """The Hermes home — HERMES_HOME, else ``~/.hermes``. ONE derivation."""
    return Path(os.path.expanduser(
        os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")))


def _resolve_runtime_root(hermes_root=None, home=None) -> Path:
    """THE runtime root — ``<hermes home>/hermes-agent``.

    The single resolution point for every row that aims at the runtime
    checkout/venv (reviewer fixup on this PR: ``check_memori_envs`` once
    derived its own root via ``home.parent`` and false-failed the live
    fleet on a healthy runtime). No second home-derivation anywhere.
    """
    if hermes_root is not None:
        return Path(hermes_root)
    return (Path(home) if home is not None else _default_home()) \
        / "hermes-agent"


def _run(argv: list) -> "subprocess.CompletedProcess":
    return subprocess.run(argv, capture_output=True, text=True, timeout=60)  # noqa: S603


# ---------------------------------------------------------------------------
# 1. hermes runtime pin
# ---------------------------------------------------------------------------

def _patch_subjects(patches_dir: Path) -> list:
    """The ``Subject:`` line of every carrier patch, prefix stripped.

    DERIVATION MOVED to ``apply_patches.patch_subjects`` (RT-6, t_d5c598c1):
    the writer now decides "already applied, skip" with this exact predicate,
    and the row decides green/red with it — one derivation or the two drift
    (a drift = the writer skips a patch this row still calls missing).
    The name stays so callers and the derivation tests keep their seam.
    """
    import apply_patches
    return apply_patches.patch_subjects(Path(patches_dir))


def _read_runtime_pin(runtime_versions_path: Path, dep_key: str) -> Optional[str]:
    try:
        data = json.loads(runtime_versions_path.read_text())
    except (OSError, ValueError):
        return None
    tag = (data.get("dependencies") or {}).get(dep_key, {}).get("tag")
    return tag if isinstance(tag, str) and tag else None


def check_runtime_pin(hermes_root=None, *, _runner: Optional[Runner] = None,
                      runtime_versions=None, patches_dir=None) -> dict:
    """Pinned-tag + carrier-patch presence against the live checkout.

    Seam-injection is REQUIRED under pytest: the default target is the
    operator's runtime checkout (git reads only, but a suite must still not
    shell out there). ``_runner`` runs argv and returns an object with
    ``returncode`` / ``stdout``; ``runtime_versions`` / ``patches_dir``
    relocate the two repo-side facts.
    """
    if _runner is None and doctor_rows.under_pytest():
        return _refused(CHECK_NAME_PIN, "_runner",
                        "hermes_root=<fake checkout> plus _runner=argv->"
                        "CompletedProcess stub; the suite must never git-read "
                        "the operator's runtime checkout")
    run = _runner or _run
    root = _resolve_runtime_root(hermes_root)
    here = Path(__file__).resolve().parent
    rv_path = Path(runtime_versions) if runtime_versions else here / RUNTIME_VERSIONS_FILE
    pdir = Path(patches_dir) if patches_dir else here.parent / "patches" / "hermes"

    def fail(detail, fix):
        return {"name": CHECK_NAME_PIN, "ok": False, "detail": detail,
                "fix": fix, "fatal": False}

    tag = _read_runtime_pin(rv_path, HERMES_DEP_KEY)
    if tag is None:
        return fail(f"{RUNTIME_VERSIONS_FILE} carries no "
                    f"dependencies.{HERMES_DEP_KEY}.tag",
                    f"Restore the pinned tag in {rv_path} (the release bumps "
                    "it there; it is the single source for this row).")
    subjects = _patch_subjects(pdir)
    #: 2.24.0 defect (t_4d99f345), the doctor_nested lock row's same wrong
    #: folder: an INSTALLED payload (the ~/.hermes/plugins fan-out) ships no
    #: patches/ directory, so the carrier MANIFEST is unreadable and this row
    #: failed with "Re-checkout the hscc repo" on a runtime that carried the
    #: carrier. The checkout-side checks (git describe, git log) need no
    #: manifest, so the row keeps verifying what it CAN read — the pin, and
    #: the named 0021 dispatch-gate carrier — and SAYS which surface it read.
    #: The other carriers stay named-but-unverified rather than silently
    #: counted, because a row that cannot see the manifest cannot honestly
    #: claim they landed.
    manifest_missing = not subjects
    if manifest_missing:
        import apply_patches  # noqa: PLC0415 — sibling module, same leg
        subjects = [apply_patches.CARRIER_0021_SUBJECT]

    def git(*args):
        return run(["git", "-C", str(root)] + list(args))

    desc = git("describe", "--tags", "HEAD")
    if getattr(desc, "returncode", 1) != 0:
        return fail(f"`git describe` failed in {root}: "
                    f"{getattr(desc, 'stderr', '').strip()[:120]}",
                    f"Point the runtime checkout at a tagged tree (the pin is "
                    f"{tag}); re-run the cutover per "
                    "docs/RELEASE-PLAN-hermes-1.0-deps.md.")
    described = desc.stdout.strip()
    # A TAG match, not a string prefix (AUDIT t_e154cfd7 BD-4).
    # `git describe` output is "<tag>" when HEAD IS the tag and
    # "<tag>-<n>-g<sha>" when HEAD is n commits past it — those two shapes and
    # nothing else sit ON the pin. The old `described.startswith(tag)` also
    # accepted a LONGER tag that happens to begin with it: a runtime on
    # v1.0.20 described "v1.0.20-3-g1234567" and satisfied a v1.0.2 pin, so a
    # row whose entire meaning is "the runtime sits ON the pinned tag" went
    # green on a drifted runtime. The class is latent only until the next tag
    # that string-prefixes the pin — pin changes make it live.
    if described != tag and not described.startswith(f"{tag}-"):
        return fail(f"runtime describes {described!r}, not the pinned {tag}",
                    f"`git -C {root} checkout -b hscc-{tag} {tag}` and re-apply "
                    "the carrier via hscc-bootstrap/apply_patches.py --set hermes.")

    hist = git("log", f"{tag}..HEAD", "--format=%s")
    if getattr(hist, "returncode", 1) != 0:
        return fail(f"`git log {tag}..HEAD` failed in {root}: "
                    f"{getattr(hist, 'stderr', '').strip()[:120]}",
                    f"Tag {tag} must exist in the runtime checkout "
                    f"(`git -C {root} fetch --tags`).")
    present = {line.strip() for line in hist.stdout.splitlines() if line.strip()}
    # Match on the DERIVED subject as a prefix: `git am` re-flows long patch
    # subjects when it writes the commit, so equality is not stable across
    # wrap width. A prefix match is sound here because the carrier subjects
    # are distinct by construction (numbered patch series).
    missing = [s for s in subjects
               if not any(c.startswith(s) for c in present)]
    if missing:
        return fail(f"{len(missing)} carrier patch(es) missing above {tag}: "
                    + "; ".join(m[:60] for m in missing[:3])
                    + (f" (+{len(missing) - 3} more)" if len(missing) > 3 else ""),
                    "`hscc-bootstrap/apply_patches.py --target "
                    f"{root} --set hermes` re-applies patches/hermes/.")
    if manifest_missing:
        return {"name": CHECK_NAME_PIN, "ok": True, "fatal": False,
                "detail": f"{described} is on the pin {tag} and carries the "
                          "0021 dispatch-gate carrier; the other carriers are "
                          f"UNVERIFIED here — the manifest {pdir} is not part "
                          "of this installed payload (the checkout at "
                          f"{root} was the only readable surface)",
                "fix": ""}
    return {"name": CHECK_NAME_PIN, "ok": True, "fatal": False,
            "detail": f"{described} carries all {len(subjects)} carrier "
                      f"patch(es) above {tag}", "fix": ""}


# ---------------------------------------------------------------------------
# 2. memori SDK — every managed env AND the runtime venv
# ---------------------------------------------------------------------------

def _managed_env_pythons(hermes_home: Path) -> list:
    """Managed-env interpreters, test-environment installs excluded.

    Deliberately mirrors (does not import) ``ensure_memori_sdk.environments``:
    that module's install root is a self-healing door, this one only reads.
    """
    found = sorted(hermes_home.glob("installs/*/environments/*/venv/bin/python"))
    return [p for p in found if p.exists()
            and not (p.parents[4] / "test-environment").exists()]


def check_memori_envs(hermes_home=None, *, hermes_root=None,
                      _runner: Optional[Runner] = None,
                      _glob: Optional[Callable[[Path], list]] = None) -> dict:
    """``import memori.embeddings`` probe per interpreter.

    Covers BOTH populations: the managed installs AND the runtime venv —
    tonight's 2.5 lesson is that ``ensure_memori_sdk``'s glob stops at the
    managed installs, so a runtime-venv rebuild dropping the SDK had no
    detector. A missing runtime venv is itself a fail: the three launchd jobs
    run directly out of it.
    """
    if _runner is None and (_glob is None and hermes_home is None) \
            and doctor_rows.under_pytest():
        return _refused(CHECK_NAME_MEMORI, "_runner / hermes_home",
                        "hermes_home=<fake tree> plus _runner=argv->"
                        "CompletedProcess stub (or _glob=home->[python paths]); "
                        "the suite must never import-probe the operator's "
                        "interpreters")
    run = _runner or _run
    home = Path(hermes_home) if hermes_home else _default_home()
    root = _resolve_runtime_root(hermes_root, home)

    envs = (_glob(home) if _glob is not None else _managed_env_pythons(home))
    runtime_py = root / "venv" / "bin" / "python"
    missing_envs, missing_runtime = [], False
    for py in envs:
        if getattr(run([str(py), "-I", "-c", MEMORI_PROBE]), "returncode", 1) != 0:
            missing_envs.append(str(py))
    if not runtime_py.exists():
        missing_runtime = True
    elif getattr(run([str(runtime_py), "-I", "-c", MEMORI_PROBE]),
                 "returncode", 1) != 0:
        missing_envs.append(str(runtime_py))

    if missing_runtime:
        return {"name": CHECK_NAME_MEMORI, "ok": False, "fatal": False,
                "detail": f"runtime venv missing at {runtime_py}",
                "fix": "Rebuild the runtime venv per "
                       "docs/RELEASE-PLAN-hermes-1.0-deps.md §2.4 — the three "
                       "launchd jobs run directly out of it."}
    if missing_envs:
        return {"name": CHECK_NAME_MEMORI, "ok": False, "fatal": False,
                "detail": f"{len(missing_envs)}/{len(envs) + 1} env(s) cannot "
                          "import memori: " + ", ".join(missing_envs[:3])
                          + (f" (+{len(missing_envs) - 3} more)"
                             if len(missing_envs) > 3 else ""),
                "fix": "hscc-bootstrap/ensure_memori_sdk.py --apply covers the "
                       "managed installs; for the runtime venv install the "
                       "same PINS into it directly (that env is outside the "
                       "ensure script's glob — this row exists for it)."}
    return {"name": CHECK_NAME_MEMORI, "ok": True, "fatal": False,
            "detail": f"memori importable in all {len(envs)} managed env(s) + "
                      "the runtime venv", "fix": ""}


# ---------------------------------------------------------------------------
# 3. gateway plist HSCC env block
# ---------------------------------------------------------------------------

def gateway_plist_path() -> str:
    """The installed gateway plist (conventional location, one launchd label)."""
    return str(Path.home() / "Library" / "LaunchAgents"
               / f"{GATEWAY_LAUNCHD_LABEL}.plist")


def check_gateway_plist_env(*, plist_path=None,
                            _load: Optional[Callable] = None) -> dict:
    """The HSCC env keys the bootstrap writes are still in the gateway plist.

    Read-only ``plistlib`` (the ``doctor_process_posture`` precedent: the
    installed file is the authority — a live process proves less). Default
    target is the operator's ``~/Library/LaunchAgents``, so under pytest
    ``plist_path=`` (or ``_load=``) must be injected.
    """
    if plist_path is None and _load is None and doctor_rows.under_pytest():
        return _refused(CHECK_NAME_PLIST, "plist_path",
                        "plist_path=<tmp plist> built from a plistlib fixture; "
                        "a suite must never read the operator's "
                        "~/Library/LaunchAgents")
    path = Path(plist_path) if plist_path else Path(gateway_plist_path())
    load = _load or plistlib.load
    name = CHECK_NAME_PLIST
    try:
        with path.open("rb") as f:
            data = load(f)
    except FileNotFoundError:
        return {"name": name, "ok": False, "fatal": False,
                "detail": f"no gateway plist at {path}",
                "fix": "Re-bootstrap the gateway job and re-apply the HSCC env "
                       "block (the 1.0.2 cutover rebuilds this plist)."}
    except Exception as exc:  # unreadable / unparseable — one honest line
        return {"name": name, "ok": False, "fatal": False,
                "detail": f"cannot parse {path}: {str(exc)[:80]}",
                "fix": "Restore the gateway plist from the last bootstrap "
                       "(`plutil -lint` it)."}
    env = (data or {}).get("EnvironmentVariables") if isinstance(data, dict) else None
    if not isinstance(env, dict):
        return {"name": name, "ok": False, "fatal": False,
                "detail": "gateway plist has no EnvironmentVariables dict",
                "fix": "Re-bootstrap the gateway job; the HSCC env block is "
                       "written with it."}
    missing = [k for k in GATEWAY_HSCC_ENV_KEYS
               if not (isinstance(env.get(k), str) and env[k].strip())]
    if missing:
        return {"name": name, "ok": False, "fatal": False,
                "detail": "gateway plist env block missing: " + ", ".join(missing),
                "fix": "Add the key(s) back under EnvironmentVariables in "
                       f"{path} and `launchctl kickstart -k gui/$UID/"
                       f"{GATEWAY_LAUNCHD_LABEL}` (caps default, augment "
                       "pair has no default — memori augmentation dies)."}
    return {"name": name, "ok": True, "fatal": False,
            "detail": f"all {len(GATEWAY_HSCC_ENV_KEYS)} HSCC env key(s) in the "
                      f"gateway plist ({path.name})", "fix": ""}


def check_gateway_service_identity(*, plist_path=None,
                                   _load: Optional[Callable] = None) -> dict:
    """Would Hermes' service-identity verifier accept the installed gateway
    job right now? (t_2b16f873, detect-only.)

    The verdict is NOT re-implemented here — it is
    ``ensure_gateway_plist.check_service_identity``, the same predicate the
    installer's invariant 4 and the red-first suite run (the
    doctor-row-registry rule: a verdict re-implemented at the reader drifts
    from the writer). This row only reads the installed file and names
    whichever of the two rules is broken — Hermes' own branches report them
    in opposite order, so an operator who saw one message may well not know
    the other arm is broken too; this row always names both.

    No gateway job installed is SKIPPED, not red (the ``doctor_supervision``
    fail-open rule — a row that calls an absent install a failure gets
    ignored, and the env-block row already owns the 'plist missing' alarm).
    """
    name = CHECK_NAME_IDENTITY
    if plist_path is None and _load is None and doctor_rows.under_pytest():
        return _refused(name, "plist_path",
                        "plist_path=<tmp plist> built from a plistlib "
                        "fixture; a suite must never read the operator's "
                        "~/Library/LaunchAgents")
    path = Path(plist_path) if plist_path else Path(gateway_plist_path())
    load = _load or plistlib.load
    try:
        with path.open("rb") as f:
            data = load(f)
    except FileNotFoundError:
        return {"name": name, "ok": True, "fatal": False,
                "detail": f"skipped — no gateway plist at {path}; nothing "
                          "installed to be wrong about (the env-block row "
                          "owns that alarm)", "fix": ""}
    except Exception as exc:  # unreadable / unparseable — one honest line
        return {"name": name, "ok": False, "fatal": False,
                "detail": f"cannot parse {path}: {str(exc)[:80]}",
                "fix": "Restore the gateway plist (`plutil -lint` it)."}
    if not isinstance(data, dict):
        return {"name": name, "ok": False, "fatal": False,
                "detail": f"{path} is not a property list dict",
                "fix": "Restore the gateway plist from the last bootstrap."}
    try:
        import ensure_gateway_plist as egp
    except ImportError:
        return {"name": name, "ok": False, "fatal": False,
                "detail": "ensure_gateway_plist not importable — the "
                          "service-identity grammar cannot be checked",
                "fix": "Deploy the hscc-bootstrap plugin next to the doctor "
                       "(re-run bootstrap)."}
    checked = egp.check_service_identity(data)
    if checked["ok"]:
        return {"name": name, "ok": True, "fatal": False,
                "detail": f"{path.name}: {egp.SUPERVISED_CHILD_KEY} set, "
                          "argv verifier-clean (gateway run + allow-set only)",
                          "fix": ""}
    return {"name": name, "ok": False, "fatal": False,
            "detail": f"SERVICE IDENTITY UNVERIFIED — {path.name}: "
                      + ", ".join(checked["problems"])
                      + " (workers die service_identity_unverified whenever "
                         "no ready gateway owner is attachable — a restart "
                         "opens that window)",
            "fix": "Run `python hscc-bootstrap/ensure_gateway_plist.py "
                   "--apply` (restores both faces: sets "
                   f"{egp.SUPERVISED_CHILD_KEY}="
                   f"{egp.SUPERVISED_CHILD_VALUE}, strips the disallowed "
                   "argv flags), then have the operator reload the job — "
                   "an edit only reaches the loaded job on reload, and "
                   "this row never touches launchd."}


def doctor_check(pin_row=None, memori_row=None, plist_row=None,
                 identity_row=None):
    """The registry entry point — :meth:`doctor_rows.build_row` calls exactly
    ``feature.doctor_check(**context)``, and a row forwards ONLY the
    ``row_kwargs`` name it declares (``pin_row`` / ``memori_row`` /
    ``plist_row`` / ``identity_row``). ``run_doctor`` supplies each name's
    value as doctor's own
    CHECK_NAME constant, so dispatch keys on an existing constant — no new
    string vocabulary between the two files. Called bare (possible only when
    no marker and no seam are in sight — a direct human call), runs all four
    and aggregates.
    """
    dispatch = {
        CHECK_NAME_PIN: check_runtime_pin,
        CHECK_NAME_MEMORI: lambda: check_memori_envs(),
        CHECK_NAME_PLIST: lambda: check_gateway_plist_env(),
        CHECK_NAME_IDENTITY: lambda: check_gateway_service_identity(),
    }
    for name in (pin_row, memori_row, plist_row, identity_row):
        if name is not None:
            return dispatch[name]()
    results = [check_runtime_pin(), check_memori_envs(),
               check_gateway_plist_env(), check_gateway_service_identity()]
    bad = [r for r in results if not r["ok"]]
    return {"name": ("hermes runtime group (pin + memori envs + gateway "
                     "plist + service identity)"),
            "ok": not bad, "fatal": False,
            "detail": "; ".join(r["detail"] for r in results),
            "fix": "; ".join(r["fix"] for r in bad) or ""}


def _refused(name: str, seam: str, how: str) -> dict:
    """The shared in-suite ERROR: names the seam, never a silent pass."""
    return {"name": name, "ok": False, "fatal": False,
            "detail": f"{name.split(' (')[0]} refused inside a pytest process "
                      f"— inject {seam}",
            "fix": f"Pass {how}."}
