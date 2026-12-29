"""Posture pin (PR #1189 round 1, card t_90f3e980): the widget-route parity
suite stays GREEN on a host where sparkrun does NOT resolve.

Twin of ``hscc-cluster/tests/test_sparkrunless_posture_cluster_t_90f3e980.py``
for THIS leg. Run 52446678646, leg hscc-api: 2 reds here —
``test_cluster_status_api_matches_cli`` (``assert 0 == 2``) and
``test_cluster_monitor_api_matches_cli`` (``assert 503 == 200``) — because
the CLI side of parity runs through the engine's resolver gate, which on a
sparkrun-less runner answers the absent payload before the patched
``run_cmd``/``subprocess`` is reached (monitor even reached the route's 503
arm). The parity tests now point ``HSCC_SPARKRUN_BIN`` at a fixture-owned
fake; this pin re-runs the whole file under the scrubbed posture to keep
that seam from silently re-opening.
"""

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TARGET = "hscc-api/tests/test_widget_route_parity.py"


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


def test_widget_route_parity_green_without_resolvable_sparkrun(tmp_path):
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
        "widget-route parity is RED on a sparkrun-less posture — the CLI side "
        "regrew the resolver-gate dependency the fixture-owned fake severs "
        f"(run 52446678646 class):\n{_tail(proc)}"
    )
    assert " passed" in proc.stdout, (
        "rc 0 but no tests reported passed — a silent no-collection would "
        f"keep this pin green for free:\n{_tail(proc)}"
    )
