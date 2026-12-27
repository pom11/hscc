"""The long-path TRAMPOLINE shape uv writes past the 127-byte shebang limit.

MEASURED, not theorised: release_check row 9 on macOS 27.2/arm64 — the
fabricated venv's python landed at a 134-char path and uv wrote

    #!/bin/sh
    '''exec' '<venv>/bin/python3' "$0" "$@"
    ' '''

i.e. a script that RUNS ON THE VENV INTERPRETER. install_cli's old strict
equality (`current == f"#!{venv_python}"`) called that drift, force-reinstalled,
got the same trampoline back, and failed the stage — so every row that installs
the CLI (4, 9, 11) died on a correct script. Accepting the trampoline is the
only satisfiable posture: no install can produce a >127-char shebang.

The refusal half stays live: a trampoline naming a FOREIGN interpreter is the
exact silent-degradation this module exists to catch.
"""

from pathlib import Path

import install_cli

TRAMPOLINE = ("#!/bin/sh\n'''exec' '{py}' \"$0\" \"$@\"\n' '''\n"
              "# -*- coding: utf-8 -*-\nimport sys\nfrom hscc_cli import main\n")


def _venv(tmp_path):
    root = tmp_path / "venv" / "bin"
    root.mkdir(parents=True)
    py = root / "python"
    py.write_text("")
    return py, root


def _noop_runner():
    calls = []

    def runner(cmd, env=None):
        calls.append(cmd)
        return 0, ""
    return runner, calls


def test_long_path_trampoline_is_accepted(tmp_path):
    """The measured uv shape: same venv bin dir, python3 → correct, no repair."""
    py, root = _venv(tmp_path)
    (root / "hscc").write_text(TRAMPOLINE.format(py=root / "python3"))
    runner, calls = _noop_runner()

    res = install_cli.install_cli(py, tmp_path / "hscc-cli", runner=runner)

    assert res["action"] == "verified", res   # entry pre-exists -> verified
    assert "trampoline" in res["shape"], res
    assert "--reinstall" not in calls[0], "a correct script must not churn"


def test_trampoline_naming_a_foreign_interpreter_still_fails(tmp_path):
    """The refusal half: an exec of another interpreter is the silent-degradation
    case this module exists for — never accepted, whatever the first line says."""
    py, root = _venv(tmp_path)
    foreign = tmp_path / "other-env" / "bin" / "python3"
    foreign.parent.mkdir(parents=True)
    foreign.write_text("")
    (root / "hscc").write_text(TRAMPOLINE.format(py=foreign))
    runner, calls = _noop_runner()

    res = install_cli.install_cli(py, tmp_path / "hscc-cli", runner=runner)

    assert res["action"] == "failed", res
    assert "--reinstall" in calls[-1], "drift must attempt the repair first"


def test_plain_drifted_shebang_still_fails(tmp_path):
    """Guard: the new acceptance is not a blanket pass — a bare /bin/sh with no
    exec line is still drift, still refused."""
    py, root = _venv(tmp_path)
    (root / "hscc").write_text("#!/bin/sh\nimport sys\n")
    runner, _ = _noop_runner()

    res = install_cli.install_cli(py, tmp_path / "hscc-cli", runner=runner)

    assert res["action"] == "failed", res
