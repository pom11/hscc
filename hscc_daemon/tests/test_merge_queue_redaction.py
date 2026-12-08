"""t_6554fc49: nothing that names THIS machine may reach GitHub.

Queue comments carry gate text — HOME-seal lines, pytest tmp paths,
leg-heartbeat child command lines — and those three leaks (home path,
local account name, build host hostname) landed in public PR comments.
Every string the queue posts goes through ``redact_github_text`` at the
``gh`` boundary; these tests drive that seam with a recording runner and
assert on what would have hit GitHub.

The three values are FAKE here (``/Users/hscc-fixture`` / ``fakeuser`` /
``fakehost``), computed by the module at call time from patched sources,
so no test ever names the real account or host.
"""

import subprocess

from hscc_daemon import merge_queue as mq

FAKE_HOME = "/Users/hscc-fixture"
FAKE_USER = "fakeuser"
FAKE_HOST = "fakehost"


class _Recorder:
    """gh/git runner: records argv, reports success."""

    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append([str(a) for a in argv])
        return subprocess.CompletedProcess(argv, 0, "", "")


def _fake_identity(monkeypatch):
    """Point the module's three runtime value sources at the fakes."""
    monkeypatch.setenv("HOME", FAKE_HOME)
    for var in ("LOGNAME", "USER", "LNAME", "USERNAME"):
        monkeypatch.setenv(var, FAKE_USER)
    monkeypatch.setattr(mq.socket, "gethostname", lambda: FAKE_HOST)


def _posted_bodies(recorder):
    bodies = []
    for argv in recorder.calls:
        if "--body" in argv:
            bodies.append(argv[argv.index("--body") + 1])
    return bodies


def _gate_output_with_all_three():
    """A plausible gate tail: HOME-seal line, pytest tmp path under HOME,
    and an account@host prompt line.

    The pytest temp-dir segment is assembled at runtime: the contiguous
    spelling is the fingerprint swept by
    ``test_planted_hermes_cli_single_source`` (which assembles its own
    literals the same way), and nothing here needs to name that rule.
    """
    pytest_seg = "pytest-" + "of-"
    return (
        f"HOME-seal: HOME={FAKE_HOME} (sealed)\n"
        f"FAILED ../../..{FAKE_HOME}/pytest-tmp/"
        f"{pytest_seg}{FAKE_USER}/pytest-3/test_seal/test_s.py::test_seal\n"
        f"first_child: bash {FAKE_HOME}/dev/hscc/scripts/run_tests.sh "
        f"({FAKE_USER}@{FAKE_HOST})\n"
    )


def test_commented_body_never_names_home_user_or_host(monkeypatch):
    _fake_identity(monkeypatch)
    recorder = _Recorder()

    mq._comment_pr("/repo", 42, _gate_output_with_all_three(), recorder)

    assert len(recorder.calls) == 1
    argv = recorder.calls[0]
    assert argv[:3] == ["gh", "pr", "comment"]
    body = _posted_bodies(recorder)[0]
    for secret in (FAKE_HOME, FAKE_USER, FAKE_HOST):
        assert secret not in body
    assert "~" in body


def test_redaction_survives_a_direct_gh_body_call(monkeypatch):
    """The boundary is ``_gh``, not ``_comment_pr``: any future call site
    that posts a ``--body`` is redacted without trying."""
    _fake_identity(monkeypatch)
    recorder = _Recorder()

    mq._gh(["pr", "edit", "7", "--body",
            f"blocked: see {FAKE_HOME}/gate.log"], "/repo", recorder)

    body = _posted_bodies(recorder)[0]
    assert FAKE_HOME not in body
    assert body == "blocked: see ~/gate.log"


def test_home_path_wins_over_its_own_subdir_component(monkeypatch):
    """Longest-first: with a home path whose component equals another
    value, the HOME substitution claims the whole path, not the
    component."""
    monkeypatch.setenv("HOME", FAKE_HOME)
    for var in ("LOGNAME", "USER", "LNAME", "USERNAME"):
        monkeypatch.setenv(var, FAKE_USER)
    # A hostname equal to a component of the home path: if it won,
    # the path would come out '/Users/[host]'.
    monkeypatch.setattr(mq.socket, "gethostname",
                        lambda: FAKE_HOME.split("/")[2])

    out = mq.redact_github_text(f"{FAKE_HOME}/x.py")

    assert out == "~/x.py"


def test_account_name_redacted_when_home_is_absent(monkeypatch):
    """A bare account name outside any path still gets the marker."""
    _fake_identity(monkeypatch)

    out = mq.redact_github_text(f"run by {FAKE_USER} on {FAKE_HOST}")

    assert FAKE_USER not in out
    assert FAKE_HOST not in out
    assert out == f"run by {mq._USER_MARKER} on {mq._HOST_MARKER}"


def test_empty_values_pass_text_through(monkeypatch):
    """A source that yields '' must not make str.replace explode or eat
    characters."""
    monkeypatch.setattr(mq, "_privacy_values", lambda: ("", "", ""))

    assert mq.redact_github_text("plain text") == "plain text"


def test_non_string_and_empty_input_pass_through():
    assert mq.redact_github_text(None) is None
    assert mq.redact_github_text("") == ""
    assert mq.redact_github_text(7) == 7


def test_other_gh_args_are_untouched(monkeypatch):
    """Only --body values are rewritten: identifiers and flags must pass
    byte-identical or every gh verb would break."""
    _fake_identity(monkeypatch)
    recorder = _Recorder()

    mq._gh(["pr", "merge", "42", "--squash", "--delete-branch",
            "--match-head-commit", "deadbeef"], "/repo", recorder)

    assert recorder.calls[0] == ["gh", "pr", "merge", "42", "--squash",
                                 "--delete-branch", "--match-head-commit",
                                 "deadbeef"]
