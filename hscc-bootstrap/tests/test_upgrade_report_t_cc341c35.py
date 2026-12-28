"""NESTED 13b: bootstrap's `Upgrading` stage report (t_cc341c35).

Design ``docs/design/2026-12-24-nested-projects.md``, Upgrading section: an
upgrade is ``brew upgrade hscc`` (or ``git pull``) + ``hscc bootstrap --yes``,
and the run must say the truth BEFORE its first write —

* state is fresh vs upgrade (registry present at ``~/.flightdeck/registry.yaml``);
* the pinned Hermes version vs ``git describe`` of the runtime checkout —
  "Bootstrap states the version it needs and the version it found";
* "It does not move a Hermes checkout that has local commits or edits; it
  stops with instructions" — the STOP is not a die: nothing has been written;
* the config keys bootstrap would set (pin_settings.PINNED, derived, never a
  second vocabulary), set-only-where-absent;
* the opt-in + rollback lines: no tree.yaml touched, sync only when you run
  it, the registry stays byte-identical, rollback = install previous version.

Fence (same law as every doctor feature module): the default targets are the
operator's live checkout and ``~/.flightdeck``, so inside a pytest process —
or a process a pytest process spawned, ``doctor_rows.under_pytest`` — the
report REFUSES unless ``_runner`` is injected. A refused report exits 0:
bootstrap harnesses spawn under pytest and must not be STOPped by a fence.

Carrier commits are NOT local work: the runtime checkout is legitimately
tag + carrier-patch commits, so a commit past the pin is "local" only when it
does not prefix-match a subject derived by ``apply_patches.patch_subjects``
(the SAME derivation the writer and the pin doctor row use).
"""

import json
from types import SimpleNamespace

import pin_settings
import upgrade_report as ur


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


def _clean(pin="v9.9.9"):
    """A runtime checkout sitting exactly on the pin, clean."""
    return _fake_runner(
        {
            ("describe", "--tags", "HEAD"): SimpleNamespace(
                returncode=0, stdout=pin + "\n", stderr=""
            ),
            ("status", "--porcelain"): SimpleNamespace(
                returncode=0, stdout="", stderr=""
            ),
            ("log", f"{pin}..HEAD", "--format=%s"): SimpleNamespace(
                returncode=0, stdout="", stderr=""
            ),
        }
    )


def _report(tmp_path, runner, **kw):
    registry = tmp_path / "flightdeck" / "registry.yaml"
    rv = tmp_path / "runtime-versions.json"
    rv.write_text(
        json.dumps({"dependencies": {"hermes-agent": {"repo": "x", "tag": "v9.9.9"}}})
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
# Hermes pin vs `git describe`
# ---------------------------------------------------------------------------


def test_clean_checkout_at_the_pin_continues(tmp_path):
    rep = _report(tmp_path, _clean())
    assert rep["exit"] == ur.EXIT_OK
    joined = "\n".join(rep["lines"])
    assert "v9.9.9" in joined  # states the version it needs
    assert "pinned" in joined and "found" in joined


def test_version_drift_stops_with_needs_and_found(tmp_path):
    runner = _fake_runner(
        {
            ("describe", "--tags", "HEAD"): SimpleNamespace(
                returncode=0, stdout="v9.8.0\n", stderr=""
            ),
            ("status", "--porcelain"): SimpleNamespace(
                returncode=0, stdout="", stderr=""
            ),
        }
    )
    rep = _report(tmp_path, runner)
    assert rep["exit"] == ur.EXIT_STOP
    joined = "\n".join(rep["lines"])
    assert "v9.9.9" in joined  # the version it needs
    assert "v9.8.0" in joined  # the version it found
    assert "STOP" in joined


def test_carrier_commits_are_not_local_work(tmp_path):
    """tag + carrier commits is the LEGAL runtime state (the pin row's own
    posture); a STOP here would stop every correctly-cut-over machine."""
    runner = _fake_runner(
        {
            ("describe", "--tags", "HEAD"): SimpleNamespace(
                returncode=0, stdout="v9.9.9-2-gabc1234\n", stderr=""
            ),
            ("status", "--porcelain"): SimpleNamespace(
                returncode=0, stdout="", stderr=""
            ),
            ("log", "v9.9.9..HEAD", "--format=%s"): SimpleNamespace(
                returncode=0, stdout="carrier one\ncarrier two\n", stderr=""
            ),
        }
    )
    rep = _report(tmp_path, runner)
    assert rep["exit"] == ur.EXIT_OK


def test_local_commits_past_the_pin_stop(tmp_path):
    runner = _fake_runner(
        {
            ("describe", "--tags", "HEAD"): SimpleNamespace(
                returncode=0, stdout="v9.9.9-3-gabc1234\n", stderr=""
            ),
            ("status", "--porcelain"): SimpleNamespace(
                returncode=0, stdout="", stderr=""
            ),
            ("log", "v9.9.9..HEAD", "--format=%s"): SimpleNamespace(
                returncode=0,
                stdout="carrier one\ncarrier two\nmy weekend hack\n",
                stderr="",
            ),
        }
    )
    rep = _report(tmp_path, runner)
    assert rep["exit"] == ur.EXIT_STOP
    joined = "\n".join(rep["lines"])
    assert "my weekend hack" in joined
    assert "STOP" in joined


def test_uncommitted_edits_stop_and_name_files(tmp_path):
    runner = _fake_runner(
        {
            ("describe", "--tags", "HEAD"): SimpleNamespace(
                returncode=0, stdout="v9.9.9\n", stderr=""
            ),
            ("status", "--porcelain"): SimpleNamespace(
                returncode=0, stdout=" M agent/gateway.py\n?? scratch.py\n", stderr=""
            ),
            ("log", "v9.9.9..HEAD", "--format=%s"): SimpleNamespace(
                returncode=0, stdout="", stderr=""
            ),
        }
    )
    rep = _report(tmp_path, runner)
    assert rep["exit"] == ur.EXIT_STOP
    joined = "\n".join(rep["lines"])
    assert "agent/gateway.py" in joined
    assert "scratch.py" in joined


def test_missing_pinned_tag_stops(tmp_path):
    """describe sits on the pin but the tag..HEAD walk fails: the tag is not
    in the checkout — 'cannot read history' is a fault, never an empty list."""
    runner = _fake_runner(
        {
            ("describe", "--tags", "HEAD"): SimpleNamespace(
                returncode=0, stdout="v9.9.9-2-gabc1234\n", stderr=""
            ),
            ("status", "--porcelain"): SimpleNamespace(
                returncode=0, stdout="", stderr=""
            ),
            ("log", "v9.9.9..HEAD", "--format=%s"): SimpleNamespace(
                returncode=128, stdout="", stderr="unknown revision"
            ),
        }
    )
    rep = _report(tmp_path, runner)
    assert rep["exit"] == ur.EXIT_STOP
    joined = "\n".join(rep["lines"])
    assert "fetch --tags" in joined


def test_describe_failure_stops(tmp_path):
    runner = _fake_runner(
        {
            ("describe", "--tags", "HEAD"): SimpleNamespace(
                returncode=128, stdout="", stderr="No names found"
            ),
            ("status", "--porcelain"): SimpleNamespace(
                returncode=0, stdout="", stderr=""
            ),
        }
    )
    rep = _report(tmp_path, runner)
    assert rep["exit"] == ur.EXIT_STOP
    assert "STOP" in "\n".join(rep["lines"])


def test_missing_runtime_pin_stops(tmp_path):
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
    assert rep["exit"] == ur.EXIT_STOP
    assert "runtime-versions.json" in "\n".join(rep["lines"])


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


def test_promise_lines_print_on_a_stop_too(tmp_path):
    """A STOPped operator still gets the full truth — especially the
    nothing-is-opted-in reassurance."""
    runner = _fake_runner(
        {
            ("describe", "--tags", "HEAD"): SimpleNamespace(
                returncode=0, stdout="v9.8.0\n", stderr=""
            ),
            ("status", "--porcelain"): SimpleNamespace(
                returncode=0, stdout="", stderr=""
            ),
        }
    )
    rep = _report(tmp_path, runner)
    assert rep["exit"] == ur.EXIT_STOP
    joined = "\n".join(rep["lines"])
    assert "byte-identical" in joined
    assert "rollback" in joined


def test_stop_block_follows_the_report(tmp_path):
    runner = _fake_runner(
        {
            ("describe", "--tags", "HEAD"): SimpleNamespace(
                returncode=0, stdout="v9.8.0\n", stderr=""
            ),
            ("status", "--porcelain"): SimpleNamespace(
                returncode=0, stdout="", stderr=""
            ),
        }
    )
    lines = _report(tmp_path, runner)["lines"]
    joined = "\n".join(lines)
    stop_i = next(i for i, ln in enumerate(lines) if "STOP" in ln)
    rollback_i = next(i for i, ln in enumerate(lines) if "rollback" in ln)
    assert stop_i > rollback_i
    assert "fix" in joined[joined.index("STOP") :]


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
    """bootstrap harnesses RUN under a pytest-spawned process; a fence is
    never a STOP — the run continues with the refusal printed, honest."""
    assert _report_refused_exit(tmp_path) == ur.EXIT_OK


def _report_refused_exit(tmp_path):
    rep = ur.build_report(
        hermes_root=tmp_path / "hermes-agent", registry_path=tmp_path / "registry.yaml"
    )
    assert rep["refused"]
    return rep["exit"]


def test_exit_stop_is_two(tmp_path):
    assert ur.EXIT_STOP == 2
