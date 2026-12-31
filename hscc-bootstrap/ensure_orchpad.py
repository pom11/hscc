"""Keep the orchpad package in every live Hermes Python environment (t_3680d6ba).

The per-profile ``orchpad`` plugin imports ``orchpad`` at load time, but
bootstrap installed the package into ONE interpreter — the runtime venv — while
Hermes runs its REPLs, gateway and workers from the managed environments under
``$HERMES_HOME/installs/<id>/environments/<env>/venv``. Measured with this
card: ``No module named orchpad`` in all 7 live environments, so the plugin
never loaded in any orchestrator REPL since 2026-11-25.

The plugin manifest is not a fix. Hermes 1.0.2's loader validates
``python_dependencies`` and never installs them — measured against a throwaway
home (spy on subprocess.run during full discovery): zero subprocess calls, and
the load-time warning is exact, "Discovery does not install dependencies";
``hermes pm repair`` only rebuilds the recorded dependency graph of the
selected generation, which contains only PM-admitted plugins, never a
directory-copied per-profile plugin like this one. So the package ships to
every target interpreter by this sweep, the same way ``ensure_memori_sdk.py``
ships the memori SDK.

  ensure_orchpad.py            report what is missing (JSON)
  ensure_orchpad.py --apply    install where missing

Targets are the environment the live launcher really runs (always, by the
launcher's own record: a live install can carry a ``test-environment`` marker
too, and skipping it left every chat on the old version), the other managed
environments — ``test-environment`` install roots excluded — PLUS the runtime
venv as an explicit target: the 2.5 lesson, re-learned by the memori doctor the day before this
card, is that the ``installs/*/environments/*/venv`` glob does not cover
``hermes-agent/venv``, and one card must not repeat that hole.

The pin, the probe and the user-managed rules are ``install_orchpad.py``'s, by
import, so the two orchpad installers can never drift: a missing package or a
regular install older than the pin is installed to the pin with ``--no-deps``;
a local/editable checkout is ``user-managed`` and never touched; a version at
or above the pin is ``present`` and never reinstalled. An environment whose
version cannot be read at all is ``unreadable`` (t_0f9ce3ca): it is reported
and never installed over — an upgrade must not blind-write into an
environment it cannot verify. Idempotent: the second run probes every target,
installs nothing, changes nothing.

An installed environment carries ``updated_from`` (the version found before
the install, ``None`` for a package that was missing entirely) so the
bootstrap stage can say how many environments it updated from which version,
instead of the old unconditional "present in every Hermes environment".
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Callable

import ensure_memori_sdk  # flat sibling: which environment the launcher runs
import install_orchpad  # flat sibling: the single source for the pin and probe

Runner = Callable[[list[str]], subprocess.CompletedProcess]


def _run(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=600)  # noqa: S603


#: Existence probe, run ONLY when the version probe (``install_orchpad._PROBE``)
#: fails, to tell a MISSING package (install it) from a BROKEN one (report it,
#: never install over it — t_0f9ce3ca). ``importlib.metadata`` offers exactly
#: this split: ``PackageNotFoundError`` is raised only when the distribution is
#: absent; any other error means the environment is present-but-broken, and a
#: pip install there would be a write into an unverified interpreter.
_ABSENT_PROBE = (
    "import importlib.metadata as m, sys\n"
    "try:\n"
    "    m.distribution('orchpad')\n"
    "except m.PackageNotFoundError:\n"
    "    print('absent')\n"
    "    sys.exit(0)\n"
    "except Exception:\n"
    "    sys.exit(1)\n"
    "print('present')\n"
)


def _presence(python: Path, run: Runner) -> str:
    """'absent' or 'unreadable' for a target whose version probe failed.

    Only the PROVEN-absent answer releases an install (fail-closed, the same
    posture as ``install_orchpad.package_install_refused``): an rc-0 'present',
    a non-zero exit, or anything unparseable all report ``unreadable``.
    """
    res = run([str(python), "-I", "-c", _ABSENT_PROBE])
    tail = (res.stdout or "").strip().splitlines()[-1:]
    if res.returncode == 0 and tail == ["absent"]:
        return "absent"
    return "unreadable"


def _same(python: Path) -> Path:
    """Identity of a venv interpreter: its resolved FOLDER plus nothing else.

    Never ``python.resolve()``: every venv's ``bin/python`` is a link to the
    one base interpreter, so resolving the file makes different venvs equal.
    """
    return python.parent.resolve()


def targets(hermes_home: Path, runtime_python: str | None = None) -> list[Path]:
    """Every live Hermes interpreter path: each managed environment, then the runtime venv.

    An install root with the ``test-environment`` marker is skipped, except
    for the one environment the launcher runs: Hermes leaves the marker on the
    LIVE install as soon as its tests ran there once. That environment comes
    from ``ensure_memori_sdk.environments`` (the launcher's own record), so
    both stages agree on what the chats load. The checkout is always the one
    under *hermes_home*, never a guess from the process environment. The runtime venv
    resolves through ``install_orchpad.resolve_venv_python`` — existence-only,
    and it honours the ``HSCC_HERMES_PYTHON`` override so bootstrap can name
    its own ``$PYBIN``; a path already covered by the glob is not repeated.
    """
    found = sorted(hermes_home.glob("installs/*/environments/*/venv/bin/python"))
    out = [p for p in found if p.exists()
           and not (p.parents[4] / "test-environment").exists()]
    seen = {_same(p) for p in out}
    out += [p for p in ensure_memori_sdk.environments(
                hermes_home, agent_dir=hermes_home / "hermes-agent")
            if _same(p) not in seen]
    runtime = install_orchpad.resolve_venv_python(hermes_home, runtime_python)
    if runtime:
        if _same(Path(runtime)) not in {_same(p) for p in out}:
            out.append(Path(runtime))
    return out


def _readable_version(text: str) -> bool:
    """True when *text* parses as a version at all (install_orchpad's own
    ladder: ``packaging.Version``, else its ``_numeric`` release prefix).

    ``installed_info``'s documented fallback turns ANY non-JSON stdout into a
    ``version`` string, so a broken environment can surface as the version
    ``"present"``; such a string is not a version, and an environment whose
    version is not a version is ``unreadable``, not ``outdated`` (t_0f9ce3ca).
    """
    try:
        from packaging.version import InvalidVersion, Version
        try:
            Version(text)
            return True
        except InvalidVersion:
            return False
    except ImportError:
        pass
    return bool(install_orchpad._numeric(text))


def _ensure_one(python: Path, apply: bool, run: Runner,
                uv: str | None) -> dict:
    """One target's package verdict, mirroring install_orchpad._ensure_package.

    Statuses are that function's vocabulary (``user-managed``, ``present``,
    ``outdated``, ``missing``, ``installed``, ``failed``) plus ``unreadable``
    (t_0f9ce3ca: the version probe failed and absence was NOT proven, so
    nothing is installed over it), so a bootstrap reader sees one language
    across both installers. The body is a copy rather than a call only
    because ``_ensure_package`` cannot thread the test-injectable ``uv``; the
    pin semantics stay single-sourced through install_orchpad's public
    helpers.
    """
    info = install_orchpad.installed_info(python, run)
    before = info["version"] if info else None
    pkg: dict = {"python": str(python), "pin": install_orchpad.PIN,
                 "expected": install_orchpad.PIN_VERSION, "found": before}
    if info is None:
        # Absence must be PROVEN before an install fires (module docstring);
        # anything else is a broken target we report instead of writing to.
        if _presence(python, run) != "absent":
            pkg["status"] = "unreadable"
            pkg["note"] = ("the orchpad version could not be read and the "
                           "package's presence is unproven — nothing was "
                           "installed over it; inspect this environment by "
                           "hand")
            return pkg
    if info and info["local"]:
        pkg["status"] = "user-managed"
        pkg["note"] = "installed from a local checkout; left as the user installed it"
        return pkg
    if info and not _readable_version(before):
        pkg["status"] = "unreadable"
        pkg["note"] = (f"the orchpad version read back as {before!r}, which is "
                       "not a version — nothing was installed over it; inspect "
                       "this environment by hand")
        return pkg
    if install_orchpad.satisfies_pin(before):
        pkg["status"] = "present"
        if before != install_orchpad.PIN_VERSION:
            pkg["note"] = "newer than the pin; left as installed"
        return pkg
    if not apply:
        pkg["status"] = "outdated" if before else "missing"
        return pkg
    res = install_orchpad.install_package(python, run, uv)
    after = install_orchpad.installed_version(python, run)
    if res.returncode == 0 and after == install_orchpad.PIN_VERSION:
        pkg["status"] = "installed"
        pkg["updated_from"] = before   # None = the package was missing
        pkg["found"] = after
        return pkg
    pkg["status"] = "failed"
    pkg["error"] = ((res.stderr or res.stdout or "").strip()
                    or f"install exited {res.returncode}")[-400:]
    return pkg


def ensure(hermes_home: Path, *, apply: bool, run: Runner = _run,
           uv: str | None = None,
           runtime_python: str | None = None) -> dict:
    """Report (and with ``apply``, repair) the orchpad package on every target.

    ``ok`` is False only for a failed install — a report-only pass that finds
    environments missing is a complete report, not a failure, same contract as
    ``ensure_memori_sdk.ensure``.
    """
    report: dict = {"pin": install_orchpad.PIN, "environments": [], "ok": True}
    for python in targets(hermes_home, runtime_python):
        env = _ensure_one(python, apply, run, uv)
        if env["status"] == "failed":
            report["ok"] = False
        report["environments"].append(env)
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true",
                    help="install where missing (default: report only)")
    ap.add_argument("--hermes-home",
                    default=os.environ.get("HERMES_HOME",
                                           str(Path.home() / ".hermes")))
    ap.add_argument("--python", default=os.environ.get("HSCC_HERMES_PYTHON"),
                    help="the runtime-venv python (default: resolve under "
                         "--hermes-home, env HSCC_HERMES_PYTHON)")
    args = ap.parse_args(argv)
    report = ensure(Path(args.hermes_home).expanduser(), apply=args.apply,
                    runtime_python=args.python)
    print(json.dumps(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
