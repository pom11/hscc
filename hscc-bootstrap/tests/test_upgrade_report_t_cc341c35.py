"""NESTED 13b + 13c: bootstrap's `Upgrading` stage report
(t_cc341c35; t_076869d2 — it never stops an install).

Design ``docs/design/2026-12-24-nested-projects.md``, Upgrading section: an
upgrade is ``brew upgrade hscc`` (or ``git pull``) + ``hscc bootstrap --yes``,
and the run must say the truth BEFORE its first write —

* state is fresh vs upgrade (registry present at ``~/.flightdeck/registry.yaml``);
* the pinned Hermes version vs the runtime checkout — "Bootstrap states the
  version it needs and the version it found";
* "It does not move a Hermes checkout that has local commits or edits" —
  and 13c's ruling: bootstrap does not move it AT ALL, so every such
  finding is a WARN line with its fix and the run continues. The 13b STOP
  answered on a real healthy machine (canary tag beside the pin + an
  untracked cache folder), froze the install, and exited 0 — every law
  here is written so that shape cannot come back.

The version question is the GRAPH — ``git merge-base --is-ancestor <pin>
HEAD`` — never the TEXT of a describe: upstream puts canary tags on the
same commits, and "v1.1.1" is the literal prefix of "v1.1.10". Untracked
files are not edits (``--untracked-files=no``): the program itself writes
cache folders into the checkout.

Carrier commits are NOT local work: the runtime checkout is legitimately
tag + carrier-patch commits, so a commit past the pin is "local" only when
it does not prefix-match a subject derived by
``apply_patches.patch_subjects`` (the SAME derivation the writer and the
pin doctor row use) — and even then it is a WARN, not a gate.

Fence (same law as every doctor feature module): the default targets are
the operator's live checkout and ``~/.flightdeck``, so inside a pytest
process — or a process a pytest process spawned, ``doctor_rows.under_pytest``
— the report REFUSES unless ``_runner`` is injected. A refused report
exits 0 with the refusal printed: bootstrap harnesses spawn under pytest
and must never be made to skip Stage 4 by a fence.
"""

import json
from types import SimpleNamespace

import pin_settings
import pytest
import upgrade_report as ur

PIN = "v9.9.9"


# ---------------------------------------------------------------------------
# Fakes: injected seams only — the suite never touches a real checkout
# ---------------------------------------------------------------------------


def _fake_runner(responses):
    """argv-runner keyed on the git subcommand tuple (argv[3:])."""
    calls = []

    def run(argv):
        calls.append(list(argv))
        key = tuple(argv[3:])
        return responses.get(key, SimpleNamespace(returncode=0, stdout="", stderr=""))

    run.calls = calls
    return run


def _ok(stdout=""):
    return SimpleNamespace(returncode=0, stdout=stdout, stderr="")


def _bad(rc=128, stderr="fatal: something"):
    return SimpleNamespace(returncode=rc, stdout="", stderr=stderr)


def _keys(anc=_ok(), desc=_ok(PIN + "\n"), status=_ok(), log=_ok()):
    """The FOUR argv keys a well-formed checkout answers, defaults: exactly
    the pin, clean, nothing past it."""
    return {
        ("merge-base", "--is-ancestor", PIN, "HEAD"): anc,
        ("describe", "--tags", "--match", "v[0-9]*", "HEAD"): desc,
        ("status", "--porcelain", "--untracked-files=no"): status,
        ("log", f"{PIN}..HEAD", "--format=%s"): log,
    }


def _clean():
    return _fake_runner(_keys())


def _report(tmp_path, runner, **kw):
    registry = tmp_path / "flightdeck" / "registry.yaml"
    rv = tmp_path / "runtime-versions.json"
    rv.write_text(
        json.dumps(
            {"dependencies": {"hermes-agent": {"repo": "x", "tag": PIN}}}
        )
    )
    pdir = tmp_path / "patches"
    pdir.mkdir(exist_ok=True)
    (pdir / "0001-carrier.patch").write_text(
        "Subject: [PATCH 1/2] carrier one\n\nbody\n"
    )
    (pdir / "0002-carrier.patch").write_text(
        "Subject: [PATCH 2/2] carrier two\n\nbody\n"
    )
    kw.setdefault("registry_path", registry)
    return ur.build_report(
        hermes_root=tmp_path / "hermes-agent",
        _runner=runner,
        runtime_versions=rv,
        patches_dir=pdir,
        **kw,
    )





# ---------------------------------------------------------------------------
# state: fresh vs upgrade
# ---------------------------------------------------------------------------


def test_fresh_state_is_named(tmp_path):
    rep = _report(tmp_path, _clean())
    assert rep["exit"] == ur.EXIT_OK
    assert rep["state"] == "fresh"
    joined = "\n".join(rep["lines"])
    assert "fresh" in joined
    assert "registry.yaml" in joined


def test_upgrade_state_is_named(tmp_path):
    reg = tmp_path / "flightdeck" / "registry.yaml"
    reg.parent.mkdir(parents=True)
    reg.write_text("projects: []\n")
    rep = _report(tmp_path, _clean(), registry_path=reg)
    assert rep["state"] == "upgrade"
    assert "upgrade" in "\n".join(rep["lines"])


# ---------------------------------------------------------------------------
# Hermes pin vs the GRAPH (13c: the ancestor check decides, describe words)
# ---------------------------------------------------------------------------


def test_clean_checkout_at_the_pin_continues(tmp_path):
    rep = _report(tmp_path, _clean())
    assert rep["exit"] == ur.EXIT_OK
    joined = "\n".join(rep["lines"])
    assert PIN in joined  # states the version it needs
    assert "pinned" in joined and "found" in joined
    assert "ancestor of HEAD" in joined
    assert rep["warn_reasons"] == []


def test_canary_tag_beside_the_pin_is_not_a_finding(tmp_path):
    """13c's raw repro: pin v1.1.1, checkout legitimately at it with carrier
    commits + a canary tag naming it. The graph says ancestor — the describe
    TEXT must never matter."""
    runner = _fake_runner(
        _keys(
            desc=_ok("canary.20261224T205128Z-v9.9.9-14-gc3135e39054\n"),
            log=_ok("carrier one\ncarrier two\n"),
        )
    )
    rep = _report(tmp_path, runner)
    assert rep["exit"] == ur.EXIT_OK
    assert rep["warn_reasons"] == []


def test_lookalike_pin_prefix_is_decided_by_the_graph(tmp_path):
    """"v9.9.9" is the literal start of "v9.9.90": a startswith-style
    compare would wave a WRONG checkout through. merge-base says not-
    ancestor, and that is the only answer that counts."""
    runner = _fake_runner(
        _keys(desc=_ok("v9.9.90\n"), anc=_bad(rc=1, stderr=""))
    )
    rep = _report(tmp_path, runner)
    assert rep["exit"] == ur.EXIT_OK  # a finding is a WARN, not a gate
    assert len(rep["warn_reasons"]) == 1
    joined = "\n".join(rep["lines"])
    assert PIN in joined and "v9.9.90" in joined  # needs AND found, named
    assert "WARN — " in joined and "fix:" in joined


def test_describe_text_never_stops_anything(tmp_path):
    """describe failing is a DISPLAY gap ("<none>"), never a finding — the
    ancestor check stands on its own."""
    runner = _fake_runner(
        _keys(desc=_bad(128, "fatal: No names found, cannot describe anything."))
    )
    rep = _report(tmp_path, runner)
    assert rep["exit"] == ur.EXIT_OK
    assert rep["warn_reasons"] == []
    joined = "\n".join(rep["lines"])
    assert "<none" in joined  # honest gap, not a fake version


def test_carrier_commits_are_not_local_work(tmp_path):
    """tag + carrier commits is the LEGAL runtime state (the pin row's own
    posture); a WARN here would nag every correctly-cut-over machine."""
    runner = _fake_runner(_keys(log=_ok("carrier one\ncarrier two\n")))
    rep = _report(tmp_path, runner)
    assert rep["exit"] == ur.EXIT_OK
    assert rep["warn_reasons"] == []


def test_local_commits_past_the_pin_warn_and_continue(tmp_path):
    runner = _fake_runner(
        _keys(log=_ok("carrier one\ncarrier two\nmy weekend hack\n"))
    )
    rep = _report(tmp_path, runner)
    assert rep["exit"] == ur.EXIT_OK
    assert any("my weekend hack" in w for w in rep["warn_reasons"])
    joined = "\n".join(rep["lines"])
    assert "WARN — " in joined and "fix:" in joined


def test_uncommitted_edits_warn_and_name_files(tmp_path):
    runner = _fake_runner(
        _keys(status=_ok(" M agent/gateway.py\n"))
    )
    rep = _report(tmp_path, runner)
    assert rep["exit"] == ur.EXIT_OK
    joined = "\n".join(rep["lines"])
    assert "agent/gateway.py" in joined
    assert "WARN — " in joined


def test_untracked_files_are_never_asked_about(tmp_path):
    """13c's second raw repro: the program itself writes cache folders
    (.fastembed_cache/) into the checkout — the question must be asked
    with --untracked-files=no, so they are never reported as edits."""
    runner = _clean()
    rep = _report(tmp_path, runner)
    status_calls = [
        argv for argv in runner.calls if "status" in argv and "--porcelain" in argv
    ]
    assert status_calls, "the report must ask `git status --porcelain`"
    for argv in status_calls:
        assert "--untracked-files=no" in argv


def test_missing_pinned_tag_warns_not_stops(tmp_path):
    """Shallow or tagless clone: merge-base cannot answer (rc 128). That is
    one WARN with its fix — the 13b shape (STOP) ended a real install."""
    runner = _fake_runner(
        _keys(anc=_bad(128, "fatal: Not a valid object name v9.9.9"))
    )
    rep = _report(tmp_path, runner)
    assert rep["exit"] == ur.EXIT_OK
    joined = "\n".join(rep["lines"])
    assert "WARN — " in joined
    assert "fetch --tags" in joined  # the fix is named with the fault


def test_unreadable_history_warns_not_stops(tmp_path):
    runner = _fake_runner(_keys(log=_bad(128, "fatal: unknown revision")))
    rep = _report(tmp_path, runner)
    assert rep["exit"] == ur.EXIT_OK
    assert any("cannot read commits past" in w for w in rep["warn_reasons"])


def test_status_failure_warns_not_stops(tmp_path):
    """A checkout that is not a git repo: every git read fails — still just
    WARN lines; bootstrap installs as it always did."""
    runner = _fake_runner(
        _keys(anc=_bad(128, "fatal: not a git repository"),
              desc=_bad(128, "fatal: not a git repository"),
              status=_bad(128, "fatal: not a git repository"))
    )
    rep = _report(tmp_path, runner)
    assert rep["exit"] == ur.EXIT_OK
    assert "not a git repository" in "\n".join(rep["lines"])


def test_missing_runtime_pin_warns_not_stops(tmp_path):
    reg = tmp_path / "flightdeck" / "registry.yaml"
    rv = tmp_path / "runtime-versions.json"
    rv.write_text(json.dumps({"dependencies": {}}))
    pdir = tmp_path / "patches"
    pdir.mkdir()
    rep = ur.build_report(
        hermes_root=tmp_path / "hermes-agent",
        registry_path=reg,
        _runner=_clean(),
        runtime_versions=rv,
        patches_dir=pdir,
    )
    assert rep["exit"] == ur.EXIT_OK
    joined = "\n".join(rep["lines"])
    assert "runtime-versions.json" in joined
    assert "WARN — " in joined


# ---------------------------------------------------------------------------
# 13c's law: NO path ends the run
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "keys",
    [
        _keys(),
        _keys(anc=_bad(128, "fatal: Not a valid object name")),
        _keys(anc=_bad(1, "")),
        _keys(anc=_bad(128, "fatal: not a git repository")),
        _keys(desc=_bad()),
        _keys(status=_ok(" M dirty.py\n")),
        _keys(status=_bad(128, "fatal: not a git repository")),
        _keys(log=_bad(128, "fatal: unknown revision")),
        _keys(log=_ok("carrier one\ncarrier two\nmy weekend hack\n")),
    ],
    ids=[
        "clean", "no-such-tag", "not-ancestor", "not-a-repo", "no-describe",
        "dirty", "status-fails", "history-unreadable", "local-commits",
    ],
)
def test_no_fakery_of_the_runtime_exits_other_than_ok(tmp_path, keys):
    """The 13c acceptance, pinned: whatever the checkout answers, the
    report's answer to bootstrap is EXIT_OK — there is no exit code left
    that could end a run that installs."""
    rep = _report(tmp_path, _fake_runner(keys))
    assert rep["exit"] == ur.EXIT_OK


def test_main_turns_a_report_fault_into_a_warn(tmp_path):
    """13c ruling 5: an exception inside the report — including an import
    fault — is a WARN line. It must not kill an install that works today."""

    def _faulty():
        raise RuntimeError("boom inside the report")

    assert ur.main(_build=_faulty) == ur.EXIT_OK


def test_main_fault_prints_the_warn_and_the_fix(capsys):
    def _faulty():
        raise RuntimeError("boom inside the report")

    ur.main(_build=_faulty)
    printed = capsys.readouterr().out
    assert "WARN — upgrade report faulted: RuntimeError: boom inside the report" in printed
    assert "fix:" in printed
    assert "the run continues" in printed


def test_no_stop_exit_code_survives_in_the_module(tmp_path):
    """13b shipped EXIT_STOP = 2; the word itself is now a smell — the
    stage has no stop to encode."""
    assert not hasattr(ur, "EXIT_STOP")
    assert "stop_reasons" not in _report(tmp_path, _clean())


# ---------------------------------------------------------------------------
# the named config keys + the standing promises
# ---------------------------------------------------------------------------


def test_config_keys_are_derived_from_pin_settings(tmp_path):
    """The stage NAMES the keys — from pin_settings.PINNED, the one table."""
    joined = "\n".join(_report(tmp_path, _clean())["lines"])
    for key in pin_settings.PINNED:
        assert key in joined, f"{key} not named"
    assert "ABSENT" in joined  # set-only-where-absent is said with the keys


def test_opt_in_and_rollback_lines_are_printed(tmp_path):
    joined = "\n".join(_report(tmp_path, _clean())["lines"])
    assert "no tree.yaml" in joined
    assert "sync only when you run it" in joined
    assert "byte-identical" in joined
    assert "rollback" in joined
    assert "previous version" in joined


def test_promise_lines_print_beside_a_warn_too(tmp_path):
    """The operator with the odd checkout gets the full truth — especially
    the nothing-is-opted-in reassurance."""
    runner = _fake_runner(_keys(anc=_bad(1, "")))
    rep = _report(tmp_path, runner)
    joined = "\n".join(rep["lines"])
    assert "WARN — " in joined  # the finding
    assert "byte-identical" in joined
    assert "rollback" in joined


def test_warn_block_follows_the_report(tmp_path):
    runner = _fake_runner(_keys(anc=_bad(1, "")))
    lines = _report(tmp_path, runner)["lines"]
    joined = "\n".join(lines)
    warn_i = next(i for i, ln in enumerate(lines) if "WARN — " in ln)
    rollback_i = next(i for i, ln in enumerate(lines) if "rollback" in ln)
    assert warn_i > rollback_i  # facts first, then the WARN + fix pair
    assert "fix" in joined[joined.index("WARN — "):]


# ---------------------------------------------------------------------------
# nothing is ever written; no shell is ever composed
# ---------------------------------------------------------------------------


def test_registry_stays_untouched(tmp_path):
    reg = tmp_path / "flightdeck" / "registry.yaml"
    reg.parent.mkdir(parents=True)
    reg.write_text("projects: [keepme]\n")
    before = reg.read_bytes()
    _report(tmp_path, _clean(), registry_path=reg)
    assert reg.read_bytes() == before


def test_git_travels_as_argv_never_shell(tmp_path):
    runner = _clean()
    _report(tmp_path, runner)
    for argv in runner.calls:
        assert argv[0] == "git" and argv[1] == "-C"
        assert isinstance(argv[2], str)
        assert all(isinstance(a, str) for a in argv)
        assert not any("&&" in a or ";" in a for a in argv)


# ---------------------------------------------------------------------------
# fence
# ---------------------------------------------------------------------------


def test_refuses_inside_pytest_without_a_runner(tmp_path):
    rep = ur.build_report(
        hermes_root=tmp_path / "hermes-agent", registry_path=tmp_path / "registry.yaml"
    )
    assert rep["refused"] is True
    assert "pytest" in "\n".join(rep["lines"])


def test_a_refused_report_exits_0(tmp_path):
    """bootstrap harnesses RUN under a pytest-spawned process; a fence must
    never skip Stage 4 — the run continues with the refusal printed."""
    assert _report_refused_exit(tmp_path) == ur.EXIT_OK


def _report_refused_exit(tmp_path):
    rep = ur.build_report(
        hermes_root=tmp_path / "hermes-agent", registry_path=tmp_path / "registry.yaml"
    )
    assert rep["refused"]
    return rep["exit"]


def test_exit_ok_is_zero(tmp_path):
    assert ur.EXIT_OK == 0
