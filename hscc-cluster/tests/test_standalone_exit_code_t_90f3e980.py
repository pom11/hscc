"""The standalone ``hscc-cluster <verb>`` entry reports a failure in its exit
code, for a person (panel) and for a script (``--json``) alike.

Run as a real process: the first version looked the key up with ``getattr`` on
a dict, which is never found, so the plain call printed the failure as normal
output and ended with 0 while the ``--json`` call was correct.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

ENGINE = Path(__file__).resolve().parents[1] / "hscc.py"


def _run(tmp_path, sparkrun, *args):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = dict(os.environ, HOME=str(home), HSCC_SPARKRUN_BIN=str(sparkrun))
    return subprocess.run(
        [sys.executable, str(ENGINE), *args],
        env=env, capture_output=True, text=True, timeout=120,
    )


@pytest.mark.parametrize("flags", [(), ("--json",)])
@pytest.mark.parametrize("verb", ["cluster-status", "jobs", "hosts"])
def test_missing_sparkrun_exits_1(tmp_path, verb, flags):
    proc = _run(tmp_path, tmp_path / "missing", verb, *flags)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "sparkrun not found" in " ".join(proc.stdout.split())


@pytest.mark.parametrize("flags", [(), ("--json",)])
def test_working_sparkrun_with_a_warning_exits_0(tmp_path, flags):
    fake = tmp_path / "sparkrun"
    fake.write_text("#!/bin/sh\necho a warning >&2\necho ok\n")
    fake.chmod(0o755)
    proc = _run(tmp_path, fake, "jobs", *flags)
    assert proc.returncode == 0, proc.stdout + proc.stderr
