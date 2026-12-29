"""Posture pin (PR #1189 round 1, card t_90f3e980): the patched-adapter
cluster-status family stays GREEN on a host where sparkrun does NOT resolve.

THE FAILURE THIS PIN KILLS. Run 52446678646, leg hscc-cluster: 11 reds in
``test_cluster_status_nodes.py`` — every CI runner is a sparkrun-less host,
and the engine's ``_sparkrun_argv_or_error`` gate answers the absent payload
BEFORE any patched ``run_cmd`` gets called, so the parser received the error
dict instead of its fixture blob. Workstation-posture green (this host has
sparkrun at ``~/.local/bin``) hid it for a full review round.

Fix doctrine: the TESTS point ``HSCC_SPARKRUN_BIN`` at a fixture-owned fake;
this pin proves the family passes a SECOND time under the full leg posture —
a real child pytest from the repo root (one process for one leg, as
``scripts/run_tests.sh`` runs it) with ``HOME`` pointed at an empty dir and
a service-managed ``PATH=/usr/bin:/bin``, so neither PATH nor the home
candidates can resolve sparkrun.

The posture is PROVEN, not assumed: a child first answers
``sparkrun_bin.sparkrun_cli() is None`` under the scrubbed env — a host that
grows a sparkrun at an absolute candidate path (/usr/local/bin…) fails THIS
pin loudly instead of silently turning it into a no-op.
"""

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TARGET = "hscc-cluster/tests/test_cluster_status_nodes.py"


def _scrubbed_env(tmp_path):
    """Leg env minus anything that resolves a real sparkrun CLI."""
    home = tmp_path / "home"
    home.mkdir()
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["PATH"] = "/usr/bin:/bin"
    env.pop("HSCC_SPARKRUN_BIN", None)
    return env


def _tail(proc, lines=40):
    return "\n".join(((proc.stdout or "") + (proc.stderr or "")).splitlines()[-lines:])


def test_cluster_status_family_green_without_resolvable_sparkrun(tmp_path):
    env = _scrubbed_env(tmp_path)

    # 1. Posture precondition: sparkrun genuinely absent in the child env.
    posture = subprocess.run(
        [sys.executable, "-c",
         "from hscc_daemon import sparkrun_bin as s; "
         "import sys; sys.exit(0 if s.sparkrun_cli() is None else 1)"],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=120,
    )
    assert posture.returncode == 0, (
        "posture precondition lost: the scrubbed child still resolves a "
        "sparkrun CLI (sparkrun_bin.sparkrun_cli() is not None) — this pin "
        "would be a no-op. A sparkrun appeared at an absolute candidate path "
        "(/opt/homebrew/bin or /usr/local/bin) that a scrubbed HOME cannot "
        "mask; re-point the pin, do not delete it:\n" + _tail(posture)
    )

    # 2. The family, as the leg runs it: real child pytest, repo-root cwd.
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", TARGET, "-p", "no:cacheprovider"],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=600,
    )
    assert proc.returncode == 0, (
        "the patched-adapter cluster-status family is RED on a sparkrun-less "
        "posture — a call path regrew the dependency the fixture-owned fake "
        f"severs (run 52446678646 class):\n{_tail(proc)}"
    )
    assert " passed" in proc.stdout, (
        "rc 0 but no tests reported passed — a silent no-collection would "
        f"keep this pin green for free:\n{_tail(proc)}"
    )
