"""TMPDIR-residue guard (P0 disk incident, t_176572a3).

The 2026-12-24/25 disk incident traced back to fixtures that call
``tempfile.mkdtemp`` and never remove the folder: the live temp dir held
434,623 ``scripts-tests-state-*`` sandboxes (one per test, autouse, since
12-06) plus thousands of other leaked fixtures. The churn is the suspected
trigger of the macOS fseventsd leak that filled the volume.

This guard makes the whole class of leak visible: it runs a SMALL subset of
this leg with ``TMPDIR`` pointed at a fresh, empty directory and asserts the
directory is EMPTY when the run is over. Any fixture that creates a temp
dir under the default temp root and does not clean it up on teardown trips
it, and the failure names every leftover prefix.

Scope discipline: the guard only ever sees the directory IT created and
passes its env into the child. It never lists, touches, or deletes anything
in the operator's real temp dir.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

_TESTS = Path(__file__).resolve().parent
_REPO = _TESTS.parent.parent

# A fast, leak-agnostic slice: the autouse conftest fixture fires for every
# one of these, and both files are pure-logic (no CLI spawns), so the whole
# child run stays in seconds.
_SUBSET = ("test_ai_name_guard.py", "test_readme_lint.py")


def test_scripts_subset_leaves_no_residue_in_tmpdir():
    """A child pytest run of the subset must leave the watched TMPDIR empty.

    Layout: a private root holds ``watched/`` (handed to the child as
    ``TMPDIR`` — the ONLY directory this test inspects) and ``ptmp/`` as the
    child's ``--basetemp``. pytest owns the basetemp tree (an explicit one
    is purged at the NEXT session start, so it legitimately lingers) —
    keeping it out of the watched dir means a non-empty watched dir can
    only ever be a fixture leaking a temp dir and forgetting to clean it.
    """
    root = Path(tempfile.mkdtemp(prefix="tmpdir-residue-guard-"))
    watched = root / "watched"
    watched.mkdir()
    env = os.environ.copy()
    env["TMPDIR"] = str(watched) + os.sep
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q",
             "--basetemp", str(root / "ptmp"),
             *[str(_TESTS / name) for name in _SUBSET]],
            cwd=str(_REPO),
            env=env,
            capture_output=True,
            text=True,
            timeout=600,
        )
        # Vacuity guard: a child that never RAN tests could "leave no
        # residue" without exercising any fixture — require a real green.
        assert proc.returncode == 0, (
            "child pytest run failed:\n" + proc.stdout[-3000:]
            + proc.stderr[-1000:]
        )
        assert "passed" in proc.stdout, (
            "child run reported no passing tests (vacuous):\n"
            + proc.stdout[-2000:]
        )
        leftovers = sorted(os.listdir(watched))
        assert not leftovers, (
            "scripts/tests fixtures leaked %d temp dir(s) into TMPDIR that "
            "no teardown removed — every leaked prefix must clean up its "
            "own path:\n%s" % (len(leftovers), "\n".join(leftovers[:40]))
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)
