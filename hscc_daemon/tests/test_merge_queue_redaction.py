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

t_8eb18434 extends the same posture to the gap forms: the host with and
without its ``.local`` suffix, the darwin ``LocalHostName``, and the
runtime guard-names file (#892's mechanism) — always fed FAKES through
the module's own seams, never the machine's real values.
"""

import subprocess

import pytest

from hscc_daemon import merge_queue as mq

FAKE_HOME = "/Users/hscc-fixture"
FAKE_USER = "fakeuser"
FAKE_HOST = "fakehost"
FAKE_HOST_LOCAL = "box-x.local"
FAKE_HOST_BARE = "box-x"
FAKE_LOCAL_HOST = "box-y"
FAKE_PRIVATE_NAME = "zeta-quilt"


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


@pytest.fixture(autouse=True)
def _no_live_machine_reads(monkeypatch, tmp_path):
    """Neutralize the runtime reads no test may take live.

    The darwin LocalHostName subprocess and the runtime guard-names file
    default here to '' / ABSENT, so a test's verdict never depends on the
    build host or an operator-local file. Tests that care re-point each
    seam at their own fake.
    """
    monkeypatch.setattr(mq, "_local_host_name", lambda: "")
    monkeypatch.setattr(mq, "_guard_names_path",
                        lambda: str(tmp_path / "no-such-names.txt"))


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


# ── t_8eb18434: the host's OTHER spellings and the runtime names file ───


def _fake_local_host(monkeypatch, host_local):
    """Identity fakes whose hostname is ``host_local`` (the .local form)."""
    monkeypatch.setenv("HOME", FAKE_HOME)
    for var in ("LOGNAME", "USER", "LNAME", "USERNAME"):
        monkeypatch.setenv(var, FAKE_USER)
    monkeypatch.setattr(mq.socket, "gethostname", lambda: host_local)


def test_dot_local_host_and_bare_form_both_redacted_in_posted_body(
        monkeypatch):
    """gethostname() returns the .local form; gate text also carried the
    BARE name — a replace of the full value alone left the bare form
    posting. Both must disappear from the argv that would hit GitHub."""
    _fake_local_host(monkeypatch, FAKE_HOST_LOCAL)
    recorder = _Recorder()

    mq._comment_pr(
        "/repo", 42,
        f"leg scripts red on {FAKE_HOST_LOCAL}\n"
        f"first_child: bash run_tests.sh ({FAKE_USER}@{FAKE_HOST_BARE})\n",
        recorder)

    body = _posted_bodies(recorder)[0]
    assert FAKE_HOST_BARE not in body  # covers the .local form too
    assert mq._HOST_MARKER in body
    assert mq._USER_MARKER in body


def test_dot_local_suffix_stripped_before_bare_can_half_claim(monkeypatch):
    """Longest-first ordering proof: the .local form is replaced WHOLE,
    leaving no '.local' residue behind the marker."""
    _fake_local_host(monkeypatch, FAKE_HOST_LOCAL)

    out = mq.redact_github_text(f"prompt: path@{FAKE_HOST_LOCAL} %")

    assert out == f"prompt: path@{mq._HOST_MARKER} %"


def test_scutil_local_host_name_redacted(monkeypatch):
    """A host LocalHostName gate text carried, with gethostname() blank,
    is still an identity value: redaction must cover it."""
    _fake_identity(monkeypatch)
    monkeypatch.setattr(mq.socket, "gethostname", lambda: "")
    monkeypatch.setattr(mq, "_local_host_name", lambda: FAKE_LOCAL_HOST)

    out = mq.redact_github_text(f"burner died on {FAKE_LOCAL_HOST} (retry)")

    assert out == f"burner died on {mq._HOST_MARKER} (retry)"


def test_local_host_name_absent_binary_is_skipped(monkeypatch):
    """scutil missing -> '' -> no host form, no raise: an error here
    would BLOCK the comment the redactor exists to sanitize."""
    def boom(*args, **kwargs):
        raise FileNotFoundError(2, "no scutil on this box")

    monkeypatch.setattr(mq, "subprocess",
                        type("F", (), {"run": staticmethod(boom)}))
    monkeypatch.setattr(mq, "sys", type("S", (), {"platform": "darwin"}))

    assert mq._local_host_name() == ""


def test_local_host_name_nonzero_exit_is_skipped(monkeypatch):
    """A scutil that exists but refuses (non-zero exit) is a skip too."""
    proc = subprocess.CompletedProcess([], 1, "", "error: try again")
    monkeypatch.setattr(mq, "subprocess",
                        type("F", (), {"run": staticmethod(
                            lambda *a, **k: proc)}))
    monkeypatch.setattr(mq, "sys", type("S", (), {"platform": "darwin"}))

    assert mq._local_host_name() == ""


def test_local_host_name_skipped_off_darwin(monkeypatch):
    """Never even fork scutil on a non-darwin runner."""
    def boom(*args, **kwargs):
        raise AssertionError("must not run scutil off darwin")

    monkeypatch.setattr(mq, "subprocess",
                        type("F", (), {"run": staticmethod(boom)}))
    monkeypatch.setattr(mq, "sys", type("S", (), {"platform": "linux"}))

    assert mq._local_host_name() == ""


def _fake_names_file(tmp_path, monkeypatch, text):
    path = tmp_path / "fake-names.txt"
    path.write_text(text, encoding="utf-8")
    monkeypatch.setattr(mq, "_guard_names_path", lambda: str(path))
    return path


def test_private_name_from_fake_names_file_gone_from_posted_body(
        monkeypatch, tmp_path):
    """A name from the runtime guard-names file (#892's mechanism) does
    not survive the boundary either — case-insensitively, and not inside
    a `-` compound, matching the guard's own boundaries."""
    _fake_identity(monkeypatch)
    _fake_names_file(tmp_path, monkeypatch,
                     f"# one name per line\n\n{FAKE_PRIVATE_NAME}\n")
    recorder = _Recorder()

    mq._comment_pr(
        "/repo", 7,
        f"asked {FAKE_PRIVATE_NAME.title()} to review;"
        f" reran the {FAKE_PRIVATE_NAME}-sandbox leg\n",
        recorder)

    body = _posted_bodies(recorder)[0]
    assert FAKE_PRIVATE_NAME not in body.lower()
    assert body.count(mq._NAME_MARKER) == 2


def test_private_name_mid_word_is_prose(monkeypatch, tmp_path):
    """The guard's LEFT boundary holds in the redactor: a banned name
    inside a longer word is not the name."""
    _fake_identity(monkeypatch)
    _fake_names_file(tmp_path, monkeypatch, "gem\n")

    assert mq.redact_github_text("management approved") == \
        "management approved"
    assert mq.redact_github_text("asked gem to review") == \
        f"asked {mq._NAME_MARKER} to review"


def test_absent_names_file_changes_nothing(monkeypatch):
    """No runtime file -> no patterns -> today's exact behaviour (the
    autouse fixture leaves it absent)."""
    _fake_identity(monkeypatch)

    out = mq.redact_github_text(
        f"run by {FAKE_USER} on {FAKE_HOST}: plain review text")

    assert out == (f"run by {mq._USER_MARKER} on {mq._HOST_MARKER}: "
                   "plain review text")
