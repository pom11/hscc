"""Bootstrap's ``Upgrading`` stage — the report before the first write
(t_cc341c35, NESTED 13b; t_076869d2, NESTED 13c — it never stops the run).

Design ``docs/design/2026-12-24-nested-projects.md``, Upgrading section:
"Other people run hscc with their own projects, boards and Hermes. Their
upgrade is ``brew upgrade hscc`` (or ``git pull``), then
``hscc bootstrap --yes``." The design then promises, line by line — nothing
changes until they opt in; the registry stays byte-identical; bootstrap
states the Hermes version it needs and the version it found, and "it does
not move a Hermes checkout that has local commits or edits"; user-set
config values are never overwritten. This module is the stage that SAYS
those facts before Stage 4 gets a chance to contradict one of them.

Contract (13c, after a STOP here froze a real healthy machine):

* REPORT-ONLY — the only subprocesses are ``git`` reads of the runtime
  checkout (``merge-base --is-ancestor``, ``describe --match 'v[0-9]*'``,
  ``status --porcelain --untracked-files=no``, ``log <pin>..HEAD``);
* it NEVER stops the run. A different version, local commits, uncommitted
  edits, a missing pin, an unreadable history, a checkout that is not a
  git repo — each is one WARN line with its fix, and bootstrap continues
  exactly as it did before this stage existed. Bootstrap does not MOVE the
  runtime checkout at all, so a finding here is information, never a
  gate; the stages that write have their own refusals. There is no path
  by which this stage ends a run that would otherwise install;
* a fault INSIDE the report (an exception, an import failure) is a WARN
  line too — an install that works today must not die on its report;
* the version question is ``git merge-base --is-ancestor <pin> HEAD``,
  never the TEXT of a describe: upstream puts canary tags on the same
  commits (a canary describe string starts nowhere near the pin yet the
  checkout IS at it), and one pin is the literal prefix of another
  ("v1.1.1" of "v1.1.10"). describe ``--match 'v[0-9]*'`` is display-only;
* untracked files are NOT edits (``--untracked-files=no``) — the program
  itself writes cache folders into the checkout (``.fastembed_cache/``).
* the config keys are NAMED from ``pin_settings.PINNED`` — the one table
  the pin stage itself walks; the stage never keeps its own list;
* the carrier-commit derivation is :func:`apply_patches.patch_subjects` —
  the same predicate the writer and the ``hermes runtime pin`` doctor row
  use, so a commit this report calls "local" can never be one the writer
  considers shipped.

Fence: the default targets are the operator's live checkout and
``~/.flightdeck``, so under pytest (or any process a pytest process
spawned — ``doctor_rows.under_pytest``) the report REFUSES unless
``_runner`` is injected. A refused report exits 0 with the refusal
printed: the bootstrap test harnesses run bootstrap.sh as a pytest-spawned
child, and a fence must never be mistaken for a finding.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Callable, Optional

import doctor_hermes_runtime as _runtime
import doctor_rows
import pin_settings

#: Bootstrap continues — the ONLY exit this module ever returns.
EXIT_OK = 0

Runner = Callable[[list], object]


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _registry_default_path() -> Path:
    """``registry.DEFAULT_REGISTRY`` — the path constant, not a copy of it.

    Same sibling walk into ``hscc-project`` that ``doctor_nested`` uses; the
    payload ships ``hscc-project`` beside ``hscc-bootstrap``, so the walk
    resolves in a deployed tree too. Import failure is a fault of the
    report, and a fault is a WARN line (:func:`main`), never a death.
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


def _stderr_of(proc) -> str:
    lines = getattr(proc, "stderr", "").strip().splitlines()
    return lines[0][:120] if lines else ""


def _porcelain_paths(stdout: str) -> list:
    """Work-tree paths from ``git status --porcelain`` output.

    Called with ``--untracked-files=no`` output only — a ``??`` line is not
    an edit and must never reach here as one.
    """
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


def _described(run: Runner, root: Path) -> str:
    """The human-facing version text — DISPLAY ONLY, never a decision.

    ``--match 'v[0-9]*'`` keeps upstream's canary tags out of the sentence
    they would garble; the decision lives in the ancestor check, which
    reads the graph, not the string.
    """
    desc = _git(run, root, "describe", "--tags", "--match", "v[0-9]*", "HEAD")
    if getattr(desc, "returncode", 1) != 0:
        return "<none — `git describe` names no v* tag>"
    return desc.stdout.strip()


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
    ``{exit, refused, state, lines, warn_reasons}`` — prints nothing, so the
    suite can assert the whole text; :func:`main` renders it.
    ``exit`` is :data:`EXIT_OK` on EVERY path — this stage has no other
    answer.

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
            "warn_reasons": [],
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
    warns: list = []  # (what, fix) — each is PRINTED and the run continues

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

    # 2. Hermes: is the pinned tag an ANCESTOR of HEAD? The graph answers
    #    that; describe only words it for the reader (13c ruling: a canary
    #    tag beside the pin, or a pin that is the prefix of a longer one,
    #    made a string comparison false-stop a healthy machine).
    pin = _runtime._read_runtime_pin(rv_path, _runtime.HERMES_DEP_KEY)
    if pin is None:
        lines.append(
            f"Hermes: pinned — not readable: "
            f"{_runtime.RUNTIME_VERSIONS_FILE} carries no "
            f"dependencies.{_runtime.HERMES_DEP_KEY}.tag"
        )
        warns.append(
            (
                f"{_runtime.RUNTIME_VERSIONS_FILE} carries no "
                f"dependencies.{_runtime.HERMES_DEP_KEY}.tag",
                f"Restore the pinned tag in {rv_path} (the release bumps it "
                "there; it is the single source for this fact); the run "
                "continues without a version comparison",
            )
        )
    else:
        anc = _git(run, root, "merge-base", "--is-ancestor", pin, "HEAD")
        anc_rc = getattr(anc, "returncode", 1)
        described = _described(run, root)
        lines.append(f"Hermes: pinned {pin}, found {described}")
        if anc_rc == 0:
            lines[-1] += " — the pin is an ancestor of HEAD"
            # local work past the pin — carrier commits are the legal
            # runtime state; only NON-carrier commits get a WARN.
            hist = _git(run, root, "log", f"{pin}..HEAD", "--format=%s")
            if getattr(hist, "returncode", 1) != 0:
                warns.append(
                    (
                        f"cannot read commits past {pin} in {root}: "
                        f"{_stderr_of(hist)}",
                        f"`git -C {root} fetch --tags`, then re-run — the "
                        "run continues untouched meanwhile",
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
                    warns.append(
                        (
                            f"{len(local)} commit(s) past {pin} are not carrier "
                            f"patches: {_joined(local, 3)}",
                            f"bootstrap does not move the runtime checkout — "
                            f"your commits stay exactly where they are; to cut "
                            f"the runtime over instead, `git -C {root} "
                            "checkout -b hscc-<newer> <newer>` and re-apply "
                            "the carrier with hscc-bootstrap/apply_patches.py "
                            "--set hermes",
                        )
                    )
        elif anc_rc == 1:
            warns.append(
                (
                    f"pinned Hermes is {pin}, but the checkout at {root} does "
                    f"not carry it (HEAD describes {described})",
                    f"bootstrap never moves the checkout: `git -C {root} "
                    f"fetch --tags && git -C {root} checkout -b hscc-{pin} "
                    f"{pin}`, re-apply the carrier with "
                    "hscc-bootstrap/apply_patches.py --set hermes, then "
                    "re-run hscc-bootstrap — the run continues as it is",
                )
            )
        else:
            # 128 and friends: the pin names nothing, the history is shallow,
            # or the directory is not a git repo — an unanswerable question
            # is a WARN with its fix, never a stopped install.
            warns.append(
                (
                    f"cannot tell whether {pin} is an ancestor of HEAD at "
                    f"{root} (git rc={anc_rc}: {_stderr_of(anc)})",
                    f"`git -C {root} fetch --tags` first — a shallow or "
                    "tagless clone cannot answer this question — or point "
                    "HERMES_HOME at the runtime checkout and re-run",
                )
            )

    # 3. dirty work tree — tracked edits only: untracked files are NOT edits
    #    (13c ruling: the program itself writes cache folders like
    #    .fastembed_cache/ into the checkout, and a STOP on them froze the
    #    very machines it was written to protect).
    status = _git(run, root, "status", "--porcelain", "--untracked-files=no")
    if getattr(status, "returncode", 1) != 0:
        warns.append(
            (
                f"`git status` failed in {root}: {_stderr_of(status)}",
                f"repair the checkout at {root} (or point HERMES_HOME at a "
                "good one), then re-run — the run continues as it is",
            )
        )
    else:
        dirty = _porcelain_paths(status.stdout)
        if dirty:
            warns.append(
                (
                    f"the Hermes checkout at {root} has uncommitted edits: "
                    f"{_joined(dirty)}",
                    f"nothing here touches them — commit or stash them in "
                    f"{root} when convenient",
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
    #    and they keep printing beside a WARN: the operator with the odd
    #    checkout needs the reassurance most of all.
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

    for why, fix in warns:
        lines.append(f"WARN — {why}")
        lines.append(f"fix: {fix}")

    return {
        "exit": EXIT_OK,
        "refused": False,
        "state": state,
        "lines": lines,
        "warn_reasons": [w for w, _ in warns],
    }


def main(_build: Optional[Callable] = None) -> int:
    """Render the report. Returns :data:`EXIT_OK` on every path — 13c's
    whole point: no finding, and no fault of this module's own, ends a
    bootstrap that would otherwise run.

    13c measured the alternative: one healthy machine, one canary tag
    beside the pin, and the install that worked last week installed
    nothing and exited 0.
    """
    try:
        report = (_build or build_report)()
    except Exception as exc:  # noqa: BLE001 — a fault inside the report is a WARN
        print(f"  WARN — upgrade report faulted: {type(exc).__name__}: {exc}")
        print(
            f"  fix: re-run `{sys.executable} {__file__}` for the traceback; "
            "the run continues — this stage writes nothing"
        )
        return EXIT_OK
    for line in report["lines"]:
        print(f"  {line}")
    return report["exit"]


if __name__ == "__main__":
    sys.exit(main())
