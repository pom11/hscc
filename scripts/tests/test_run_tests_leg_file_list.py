"""HSCC_LEG_FILE_LIST narrows ONE leg to a file list — everything else 64 (t_349f4333).

Same stub-interpreter seam as test_run_tests_reporting_flags.py: the thing
under test is the argv pytest ACTUALLY receives, not the script text. The
fail-closed cases run NO stub leg at all (argv file stays empty), the same
posture as an unknown leg name.
"""

import os
import subprocess
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
REPO = SCRIPTS.parent
RUNNER = SCRIPTS / "run_tests.sh"

LEG = "hscc-commands"  # a real, cheap roster leg

STUB = """#!/usr/bin/env bash
set -u
for a in "$@"; do printf '%s\\n' "$a" >> "$STUB_ARGV"; done
printf '__END__\\n' >> "$STUB_ARGV"
echo "1 passed in 0.1s"
exit 0
"""


def _run(tmp_path, *, legs=LEG, leg_file_list=None):
    stub = tmp_path / "stub_py.sh"
    stub.write_text(STUB)
    stub.chmod(0o755)
    argv_file = tmp_path / "argv.txt"
    argv_file.write_text("")
    log = tmp_path / "run.log"

    env = dict(os.environ)
    env.update({
        "HSCC_TEST_PY": str(stub),
        "STUB_ARGV": str(argv_file),
        "HSCC_LEG_HEARTBEAT_SECONDS": "0",
        "HSCC_TEST_LEGS": legs,
    })
    if leg_file_list is not None:
        env["HSCC_LEG_FILE_LIST"] = str(leg_file_list)

    with open(log, "wb") as fh:
        proc = subprocess.run(["bash", str(RUNNER)], stdout=fh,
                              stderr=subprocess.STDOUT, env=env,
                              timeout=180, cwd=str(REPO))

    invocations, cur = [], []
    for line in argv_file.read_text().splitlines():
        if line == "__END__":
            invocations.append(cur)
            cur = []
        else:
            cur.append(line)
    return invocations, log.read_text(), proc.returncode


def _leg_files(n=2):
    files = sorted((REPO / LEG / "tests").glob("test_*.py"))[:n]
    return [str(f.relative_to(REPO)) for f in files]


def test_unset_the_leg_still_runs_its_whole_dir(tmp_path):
    invocations, log, rc = _run(tmp_path)
    assert rc == 0, log
    assert invocations and str(REPO / LEG / "tests") in invocations[0]
    assert "NOT the full leg" not in log


def test_armed_the_targets_are_the_files_and_NOT_the_dir(tmp_path):
    files = _leg_files()
    lst = tmp_path / "list.txt"
    lst.write_text("".join(f + "\n" for f in files))
    invocations, log, rc = _run(tmp_path, leg_file_list=lst)
    assert rc == 0, log
    argv = invocations[0]
    for f in files:
        assert str(REPO / f) in argv, argv
    assert str(REPO / LEG / "tests") not in argv
    assert "leg subset: 2 of" in log
    # the flag promise of the full-leg line survives the target swap
    for flag in ("-q", "-rs", "-rf", "-p", "no:cacheprovider", "-m", "not loadstress"):
        assert flag in argv


def test_several_legs_selected_with_a_list_exits_64_before_any_leg(tmp_path):
    lst = tmp_path / "list.txt"
    lst.write_text(str(_leg_files(1)[0]) + "\n")
    invocations, log, rc = _run(tmp_path, legs="hscc-commands scripts",
                                leg_file_list=lst)
    assert rc == 64, log
    assert not invocations, "a file list over several legs must run nothing"


def test_a_line_outside_the_leg_dir_exits_64(tmp_path):
    lst = tmp_path / "list.txt"
    lst.write_text("hscc-api/tests/test_whatever.py\n")
    invocations, log, rc = _run(tmp_path, leg_file_list=lst)
    assert rc == 64, log
    assert not invocations


def test_a_line_for_a_file_that_does_not_exist_exits_64(tmp_path):
    lst = tmp_path / "list.txt"
    lst.write_text(f"{LEG}/tests/test_no_such_file_here.py\n")
    invocations, log, rc = _run(tmp_path, leg_file_list=lst)
    assert rc == 64, log
    assert not invocations


def test_a_line_with_whitespace_exits_64(tmp_path):
    lst = tmp_path / "list.txt"
    lst.write_text(f"{LEG}/tests/a b.py\n")
    invocations, log, rc = _run(tmp_path, leg_file_list=lst)
    assert rc == 64, log
    assert not invocations
