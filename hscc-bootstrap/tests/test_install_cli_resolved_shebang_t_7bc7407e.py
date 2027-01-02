"""A shebang naming the SAME interpreter through the venv's symlink: correct,
not drift.

MEASURED, not theorised: scheduled run 53280627879 (the 12-row check's first),
macos row 4 — a release_check sandbox whose ``venv/`` is a symlink to the run's
shared fabricated venv. The runner's installer wrote the RESOLVED path as the
console-script shebang:

    #!/private/tmp/hscc-release-check-4ewm7rhj/work/fabricated-venv/bin/python3

while the check's expectation is the literal path bootstrap passed
(``<sandbox>/home/.hermes/hermes-agent/venv/bin/python3``). Both name the same
file — the CLI RUNS ON THE VENV INTERPRETER, install_cli's whole purpose.
Strict string equality called it drift, force-reinstalled, got the same string
back, and failed the stage — killing rows 4,5,7,8,9,11 on a correct script.

This is the trampoline precedent again (test_install_cli_trampoline.py): the
second legal shape is accepted by WHAT IT RUNS, and the refusal half stays
live — a shebang naming a DIFFERENT interpreter is still the silent
degradation this module exists to catch.
"""

import os
from pathlib import Path

import install_cli

BODY = "# -*- coding: utf-8 -*-\nimport sys\nfrom hscc_cli import main\n"


def _sandbox_shape(tmp_path):
    """The release_check fabrication: a real fabricated venv, a sandbox whose
    venv/ symlinks to it, and the LITERAL python path bootstrap passes."""
    fv_bin = tmp_path / "work" / "fabricated-venv" / "bin"
    fv_bin.mkdir(parents=True)
    py = fv_bin / "python3"
    py.write_text("")
    agent = tmp_path / "work" / "sandbox-r4" / "home" / ".hermes" / "hermes-agent"
    agent.mkdir(parents=True)
    (agent / "venv").symlink_to(fv_bin.parent)
    return agent / "venv" / "bin" / "python3", fv_bin


def _noop_runner():
    calls = []

    def runner(cmd, env=None):
        calls.append(cmd)
        return 0, ""
    return runner, calls


def test_resolved_shebang_same_interpreter_is_accepted(tmp_path):
    """The run-53280627879 shape: resolved-path shebang == this venv's
    python3 → correct, no repair churn."""
    venv_python, fv_bin = _sandbox_shape(tmp_path)
    resolved = Path(os.path.realpath(venv_python))
    assert resolved != venv_python, "the shape must actually resolve"
    (fv_bin / "hscc").write_text(f"#!{resolved}\n{BODY}")
    runner, calls = _noop_runner()

    res = install_cli.install_cli(venv_python, tmp_path / "hscc-cli",
                                  runner=runner)

    assert res["action"] == "verified", res
    assert "same file" in res["shape"], res
    assert "--reinstall" not in calls[0], "a correct script must not churn"


def test_resolved_shebang_to_a_foreign_interpreter_still_fails(tmp_path):
    """The refusal half: a different file, however adjacent, is drift."""
    venv_python, fv_bin = _sandbox_shape(tmp_path)
    foreign = fv_bin / "python2"          # a different file, same bin dir
    foreign.write_text("")
    (fv_bin / "hscc").write_text(f"#!{foreign}\n{BODY}")
    runner, _calls = _noop_runner()

    res = install_cli.install_cli(venv_python, tmp_path / "hscc-cli",
                                  runner=runner)

    assert res["action"] == "failed", res
