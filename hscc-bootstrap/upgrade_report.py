"""Bootstrap's ``Upgrading`` stage — the report before the first write
(t_cc341c35, NESTED 13b).

Design ``docs/design/2026-12-24-nested-projects.md``, Upgrading section:
"Other people run hscc with their own projects, boards and Hermes. Their
upgrade is ``brew upgrade hscc`` (or ``git pull``), then
``hscc bootstrap --yes``." The design then promises, line by line — nothing
changes until they opt in; the registry stays byte-identical; bootstrap
states the Hermes version it needs and the version it found, and "it does
not move a Hermes checkout that has local commits or edits; it stops with
instructions"; user-set config values are never overwritten. This module is
the stage that SAYS those facts before Stage 4 gets a chance to contradict
one of them.

Contract:

* REPORT-ONLY — the only subprocesses are ``git`` reads of the runtime
  checkout (``describe``, ``status --porcelain``, ``log <pin>..HEAD``);
* a STOP (exit :data:`EXIT_STOP`) lists every reason with its fix, then
  bootstrap ends the run at exit 0 — nothing has been written, so this is a
  stop, not a death;
* the config keys are NAMED from ``pin_settings.PINNED`` — the one table
  the pin stage itself walks; the stage never keeps its own list;
* the carrier-commit derivation is :func:`apply_patches.patch_subjects` —
  the same predicate the writer and the ``hermes runtime pin`` doctor row
  use, so a commit this report calls "local" can never be one the writer
  considers shipped (two derivations drift; a drift STOPs a healthy
  machine or waves a dirty one into the write stages).

Fence: the default targets are the operator's live checkout and
``~/.flightdeck``, so under pytest (or any process a pytest process
spawned — ``doctor_rows.under_pytest``) the report REFUSES unless
``_runner`` is injected. A refused report exits 0: the bootstrap test
harnesses run bootstrap.sh as a pytest-spawned child, and a fence must
never be mistaken for a STOP — the run continues, with the refusal
printed.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Callable, Optional

import doctor_hermes_runtime as _runtime
import doctor_rows
import pin_settings

#: Bootstrap continues.
EXIT_OK = 0
#: Report-only stop: reasons + instructions were printed; NOTHING was
#: written, so bootstrap.sh takes this branch as `exit 0`, not a death.
EXIT_STOP = 2

Runner = Callable[[list], object]


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _registry_default_path() -> Path:
    """``registry.DEFAULT_REGISTRY`` — the path constant, not a copy of it.

    Same sibling walk into ``hscc-project`` that ``doctor_nested`` uses; the
    payload ships ``hscc-project`` beside ``hscc-bootstrap``, so the walk
    resolves in a deployed tree too. Import failure is a caller-visible
    fault (die rc), never a silently-skipped fact.
    """
    proj = str(_repo_root() / "hscc-project")
    if proj not in sys.path:
        sys.path.insert(0, proj)
    from flightdeck.core import registry  # noqa: PLC0415

    return Path(os.path.expanduser(registry.DEFAULT_REGISTRY))


# ---------------------------------------------------------------------------
# the git reads (argv only — never composed shell)
# ---------------------------------------------------------------------------


def _git(run: Runner, root: Path, *args: str):
    return run(["git", "-C", str(root)] + list(args))


def _porcelain_paths(stdout: str) -> list:
    """Work-tree paths from ``git status --porcelain`` output."""
    paths = []
    for line in stdout.splitlines():
        if not line.strip():
            continue
        p = line[3:].strip() if len(line) > 3 else ""
        if " -> " in p:  # a rename names both sides — keep the new
            p = p.split(" -> ", 1)[1]
        if p:
            paths.append(p)
    return paths


# ---------------------------------------------------------------------------
# the report
# ---------------------------------------------------------------------------


def _joined(items: list, limit: int = 5) -> str:
    head = ", ".join(str(i) for i in items[:limit])
    if len(items) > limit:
        head += f" (+{len(items) - limit} more)"
    return head


def build_report(
    hermes_root=None,
    registry_path=None,
    *,
    _runner: Optional[Runner] = None,
    runtime_versions=None,
    patches_dir=None,
) -> dict:
    """Assemble the Upgrading report. Returns
    ``{exit, refused, state, lines, stop_reasons}`` — prints nothing, so the
    suite can assert the whole text; :func:`main` renders it.

    Injection seams (all required to run the report inside a test):
    ``_runner`` argv→CompletedProcess, ``hermes_root``/``registry_path``
    relocated targets, ``runtime_versions``/``patches_dir`` the two
    repo-side facts (defaults resolve beside this module, the same files
    ``doctor_hermes_runtime`` and ``apply_patches`` use).
    """
    if _runner is None and doctor_rows.under_pytest():
        return {
            "exit": EXIT_OK,
            "refused": True,
            "state": "unknown",
            "stop_reasons": [],
            "lines": [
                "upgrade report REFUSED inside a pytest process — the "
                "default target is the operator's live runtime checkout "
                "and ~/.flightdeck",
                "fix: pass _runner=argv->CompletedProcess with "
                "hermes_root=/registry_path= — skipping the upgrade "
                "report; the bootstrap run continues, nothing written",
            ],
        }
    run = _runner or _runtime._run
    root = _runtime._resolve_runtime_root(hermes_root)
    reg = Path(registry_path) if registry_path is not None else _registry_default_path()
    here = Path(__file__).resolve().parent
    rv_path = (
        Path(runtime_versions)
        if runtime_versions
        else here / _runtime.RUNTIME_VERSIONS_FILE
    )
    pdir = Path(patches_dir) if patches_dir else _repo_root() / "patches" / "hermes"

    lines: list = []
    stops: list = []  # (why, fix)

    # 1. state — fresh vs upgrade (existence only; the registry is never read,
    #    let alone written: it stays byte-identical through this stage).
    upgrade = reg.exists()
    state = "upgrade" if upgrade else "fresh"
    lines.append(
        f"state: {'upgrade' if upgrade else 'fresh'} — "
        + (
            f"registry at {reg}"
            if upgrade
            else f"no registry at {reg} (nothing grouped, nothing to preserve)"
        )
    )

    # 2. Hermes: the version this build needs vs the checkout's git describe.
    pin = _runtime._read_runtime_pin(rv_path, _runtime.HERMES_DEP_KEY)
    if pin is None:
        lines.append(
            f"Hermes: pinned — not readable: "
            f"{_runtime.RUNTIME_VERSIONS_FILE} carries no "
            f"dependencies.{_runtime.HERMES_DEP_KEY}.tag"
        )
        stops.append(
            (
                f"{_runtime.RUNTIME_VERSIONS_FILE} carries no "
                f"dependencies.{_runtime.HERMES_DEP_KEY}.tag",
                f"Restore the pinned tag in {rv_path} (the release bumps it "
                "there; it is the single source for this fact).",
            )
        )
    else:
        desc = _git(run, root, "describe", "--tags", "HEAD")
        if getattr(desc, "returncode", 1) != 0:
            lines.append(
                f"Hermes: pinned {pin}, found: <none — `git describe` failed in {root}>"
            )
            stops.append(
                (
                    f"the runtime checkout at {root} has no tagged version "
                    f"(needs {pin})",
                    f"`git -C {root} fetch --tags` first; if it still names "
                    f"nothing, cut the runtime over to {pin} per "
                    "docs/RELEASE-PLAN-hermes-1.0-deps.md",
                )
            )
        else:
            described = desc.stdout.strip()
            if described.startswith(pin):
                lines.append(
                    f"Hermes: pinned {pin}, found {described} — the "
                    "runtime checkout is at the pin"
                )
            else:
                lines.append(
                    f"Hermes: pinned {pin}, found {described} — needs and found differ"
                )
                stops.append(
                    (
                        f"pinned Hermes is {pin}, the runtime checkout "
                        f"describes {described}",
                        f"bootstrap never moves the checkout: "
                        f"`git -C {root} fetch --tags && git -C {root} "
                        f"checkout -b hscc-{pin} {pin}`, re-apply the carrier "
                        "with hscc-bootstrap/apply_patches.py --set hermes, "
                        "then re-run hscc-bootstrap",
                    )
                )
            # local work past the pin — only meaningful when the walk can
            # run; a failed walk is a fault, never an empty list.
            hist = _git(run, root, "log", f"{pin}..HEAD", "--format=%s")
            if getattr(hist, "returncode", 1) != 0:
                stops.append(
                    (
                        f"pinned tag {pin} is not in the runtime checkout at {root}",
                        f"`git -C {root} fetch --tags`, then re-run",
                    )
                )
            else:
                import apply_patches  # noqa: PLC0415 — one derivation, on demand

                carriers = apply_patches.patch_subjects(pdir)
                present = [s.strip() for s in hist.stdout.splitlines() if s.strip()]
                # prefix match, same rule as check_runtime_pin: `git am`
                # re-flows long subjects, so equality is not stable.
                local = [
                    s for s in present if not any(s.startswith(c) for c in carriers)
                ]
                if local:
                    stops.append(
                        (
                            f"{len(local)} commit(s) past {pin} are not carrier "
                            f"patches: {_joined(local, 3)}",
                            f"commit your work elsewhere than the runtime "
                            f"checkout: rebase or drop them (`git -C {root} "
                            "…`), then re-run hscc-bootstrap",
                        )
                    )

    # 3. dirty work tree — edits stop the run the same way local commits do.
    status = _git(run, root, "status", "--porcelain")
    if getattr(status, "returncode", 1) != 0:
        stops.append(
            (
                f"`git status --porcelain` failed in {root}: "
                f"{getattr(status, 'stderr', '').strip()[:120]}",
                f"repair the checkout at {root} (or point HERMES_HOME at a "
                "good one), then re-run",
            )
        )
    else:
        dirty = _porcelain_paths(status.stdout)
        if dirty:
            stops.append(
                (
                    f"the Hermes checkout at {root} has uncommitted edits: "
                    f"{_joined(dirty)}",
                    f"commit or stash them in {root} (nothing here touches "
                    "them), then re-run hscc-bootstrap",
                )
            )

    # 4. the config keys Stage 4 may set — named from the one table.
    lines.append(
        "config keys this run may set: "
        + ", ".join(pin_settings.PINNED)
        + " — written only where the key is ABSENT; a value you "
        "set is never rewritten; every write is printed"
    )

    # 5. the standing promises — printed for fresh and upgrade alike,
    #    and they keep printing on a STOP: a stopped operator needs the
    #    reassurance most of all.
    lines.append(
        "opt-in: no tree.yaml touched, no project grouped, no "
        "Hermes project written — sync only when you run it"
    )
    lines.append(
        f"registry: {reg} stays byte-identical through upgrade, use and rollback"
    )
    lines.append(
        "rollback: install the previous version — it ignores the "
        "tree file; cards carrying the new lines run as ordinary "
        "cards"
    )

    for why, fix in stops:
        lines.append(f"STOP — {why}")
        lines.append(f"fix: {fix}")

    return {
        "exit": EXIT_STOP if stops else EXIT_OK,
        "refused": False,
        "state": state,
        "lines": lines,
        "stop_reasons": [w for w, _ in stops],
    }


def main() -> int:
    report = build_report()
    for line in report["lines"]:
        print(f"  {line}")
    return report["exit"]


if __name__ == "__main__":
    sys.exit(main())
