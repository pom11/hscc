"""Tests for scripts/install_dep_watcher.sh — the generated-wrapper install.

Two eras of the same defect class, both pinned here.

t_3aadd2c0 (the binding): Hermes resolves a bare ``--script NAME`` ONLY against
the bound home's ``scripts/`` dir ($HERMES_HOME/scripts; profiles never share
files). The installer used to hard-code the SHARED ~/.hermes/scripts while
``hermes cron create`` bound the INVOKING profile's home — the mismatch made
hscc-dep-watcher fail 17 consecutive daily runs ("Script not found"). The stub
destination and the cron binding must resolve from the SAME home, namely
$HERMES_HOME (default ~/.hermes).

t_95eb9f15 → t_accbc5da (the content): the installer used to `cp` the poller into
that dir, which left a SECOND copy of the code on the host that nothing
re-checked — a deployed copy older than the repo's is a watcher running stale
code, and (because the stale copy predated stamping) it read as
`not configured`. The class is now removed rather than detected: the installer
generates a stub that runs the repo's file, so there is no second copy to go
stale. These tests pin the stub's shape, the retired copy's removal, and the
stub's own failure mode — a baked repo path that no longer exists.
"""

import os
import re
import shutil
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
INSTALLER = os.path.join(REPO, "scripts", "install_dep_watcher.sh")
POLLER = os.path.join(REPO, "scripts", "dep_pr_watcher.py")
# The stub is named after the CRON JOB, not the repo script (t_accbc5da): an
# operator who cats the deployed file must see it is generated, and the
# copy-shape leaf (`dep_pr_watcher.py`) must end up EMPTY under scripts/.
WRAPPER = "hscc-dep-watcher.py"
RETIRED = "dep_pr_watcher.py"


def _run(tmp_path, *, args=(), hermes_home=None, log_name="cron_stub.log",
         path_extra=None):
    """Run the installer with HOME=tmp_path/home and HERMES_HOME=hermes_home.

    ``hermes`` itself is stubbed: the installer prefers
    ``$HOME/.hermes/hermes-agent/venv/bin/hermes``, so we plant an executable
    there that appends its argv to $log_name. Nothing touches the real cron.
    ``path_extra`` prepends a directory of extra fake executables (e.g. a fake
    ``brew`` for the TARGET-resolution tests).
    """
    home = tmp_path / "home"
    stub_bin = home / ".hermes" / "hermes-agent" / "venv" / "bin"
    # exist_ok: a test may call _run twice on the same tmp_path (install then uninstall).
    stub_bin.mkdir(parents=True, exist_ok=True)
    log = tmp_path / log_name
    stub = stub_bin / "hermes"
    stub.write_text(
        '#!/usr/bin/env bash\n'
        f'printf \'%s\\n\' "$*" >> "{log}"\n'
        'exit 0\n'
    )
    stub.chmod(0o755)

    env = dict(os.environ)
    env["HOME"] = str(home)
    if hermes_home is None:
        env.pop("HERMES_HOME", None)
    else:
        env["HERMES_HOME"] = str(hermes_home)
    # Never let a PATH `hermes` shadow the stub (the installer falls back to it).
    env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
    if path_extra:
        env["PATH"] = f"{path_extra}:{env['PATH']}"
    proc = subprocess.run(
        ["bash", INSTALLER, *args], capture_output=True, text=True, env=env,
        cwd=str(tmp_path), timeout=60,
    )
    return proc, (log.read_text() if log.exists() else "")


# ── the binding (t_3aadd2c0) ────────────────────────────────────────────────

def test_installer_binds_scripts_dir_to_hermes_home(tmp_path):
    """Stub destination == $HERMES_HOME/scripts, not the hard-coded shared dir."""
    profile_home = tmp_path / "profile"
    proc, log = _run(tmp_path, hermes_home=profile_home)
    assert proc.returncode == 0, proc.stderr
    stub = profile_home / "scripts" / WRAPPER
    assert stub.is_file(), "the generated stub must land inside the bound home's scripts/"
    # The stub (== the same home `hermes cron create` binds) received the job.
    assert "cron create" in log and f"--script {WRAPPER}" in log
    assert "--name hscc-dep-watcher" in log
    # remove-before-create keeps idempotency.
    assert log.index("cron remove hscc-dep-watcher") < log.index("cron create")
    # And it must NOT have leaked into the (now distinct) shared location.
    shared = tmp_path / "home" / ".hermes" / "scripts" / WRAPPER
    assert not shared.exists()


def test_default_home_unchanged_when_hermes_home_unset(tmp_path):
    """Without HERMES_HOME the installer keeps using ~/.hermes (shared home)."""
    proc, _log = _run(tmp_path, hermes_home=None)
    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / "home" / ".hermes" / "scripts" / WRAPPER).is_file()


def test_uninstall_removes_from_the_same_home(tmp_path):
    """--uninstall deletes exactly what a matching install created, in that home,
    plus the file the retired copy shape left there."""
    profile_home = tmp_path / "profile"
    proc, log = _run(tmp_path, hermes_home=profile_home)
    assert proc.returncode == 0, proc.stderr
    stub = profile_home / "scripts" / WRAPPER
    assert stub.is_file()
    leftover = profile_home / "scripts" / RETIRED
    leftover.write_text("a copy an old installer left\n")
    proc, log = _run(tmp_path, args=("--uninstall",), hermes_home=profile_home,
                     log_name="cron_stub_uninstall.log")
    assert proc.returncode == 0, proc.stderr
    assert not stub.exists()
    assert not leftover.exists(), "the retired copy is a decoy; uninstall clears it too"
    assert "cron remove hscc-dep-watcher" in log


def test_static_drift_pins():
    """Guard against re-hard-coding the shared path (the original bug shape) and
    against the `cp` coming back (the shape t_accbc5da removed)."""
    src = open(INSTALLER, encoding="utf-8").read()
    assert 'HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"' in src
    assert 'HERMES_SCRIPTS="$HERMES_HOME/scripts"' in src
    assert 'HERMES_SCRIPTS="$HOME/.hermes/scripts"' not in src
    assert 'cp "$SCRIPT_DIR' not in src, "this installer must not copy the poller again"


# ── the content (t_accbc5da): a generated stub, not a second copy ───────────

def test_the_deployed_file_is_a_generated_stub_running_the_repo_file(tmp_path):
    """No second copy of the poller may exist on the host. The deployed file is
    generated, names the repo's poller, and holds no poller code of its own."""
    profile_home = tmp_path / "profile"
    proc, _log = _run(tmp_path, hermes_home=profile_home)
    assert proc.returncode == 0, proc.stderr
    stub = (profile_home / "scripts" / WRAPPER).read_text()
    assert stub.startswith("#!/usr/bin/env python3")
    assert "# GENERATED by" in stub
    assert f"# HSCC-TARGET: {POLLER}" in stub
    assert f'TARGET = "{POLLER}"' in stub
    # The whole point: the poller's code is NOT in the installed file.
    assert open(POLLER, encoding="utf-8").read() not in stub
    assert "def " not in stub, "a stub with a def in it is a copy again"
    # .py, not .sh: Hermes picks the interpreter by extension and the poller
    # needs Hermes' own venv (hermes_cli.kanban_db). See the installer header.
    assert WRAPPER.endswith(".py")


def test_running_the_stub_runs_the_repo_file(tmp_path):
    """The handoff works: executing the generated stub executes the CHECKOUT's
    dep_pr_watcher.py — argparse's own usage line is the evidence, and it is the
    checkout's file whose ``_stamp_module()`` then resolves the checkout's
    hscc_daemon/cron_watchers.py first (t_77db1513, pinned in
    test_dep_pr_watcher.py). That chain is why the job stamps through git's
    module instead of the deployed plugin's older one.

    ``--help`` is the probe: argparse exits before main(), so nothing is
    scheduled, created or stamped by the probe itself."""
    profile_home = tmp_path / "profile"
    proc, _log = _run(tmp_path, hermes_home=profile_home)
    assert proc.returncode == 0, proc.stderr
    stub = profile_home / "scripts" / WRAPPER
    run = subprocess.run(
        [sys.executable, str(stub), "--help"], capture_output=True, text=True,
        timeout=60,
    )
    assert run.returncode == 0, run.stderr
    assert "usage: dep_pr_watcher.py" in run.stdout, run.stdout
    assert "dependency-bump PRs" in run.stdout, run.stdout


def test_installer_removes_the_copy_the_old_shape_left(tmp_path):
    """The transition, closed on the host rather than just in git. A leftover
    ``dep_pr_watcher.py`` under scripts/ is the file a pre-wrapper cron binding
    runs; re-installing must delete it (and say so), or a stale second copy
    stays one re-registration away from running again."""
    profile_home = tmp_path / "profile"
    (profile_home / "scripts").mkdir(parents=True)
    leftover = profile_home / "scripts" / RETIRED
    leftover.write_text("# the Sep-29 build, stamping nothing\n")

    proc, _log = _run(tmp_path, hermes_home=profile_home)
    assert proc.returncode == 0, proc.stderr
    assert not leftover.exists(), "the retired copy must not survive a re-install"
    assert "removed the deployed copy" in proc.stdout, proc.stdout
    assert (profile_home / "scripts" / WRAPPER).is_file()


def test_static_wrapper_and_roster_agree():
    """cron_watchers.py prints the installer as the fix and the installer names
    the file it generates — pin that the roster's copy-shape path (the one
    deployed_copy_drift looks at for a leftover) is still this installer's
    retired leaf, and that the stub it now generates is named for the job."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "cw_roster", os.path.join(REPO, "hscc_daemon", "cron_watchers.py"))
    assert spec is not None and spec.loader is not None
    cw = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cw)
    row = cw.WATCHERS["dep_pr_watcher"]
    assert row["deploy"] == cw.DEPLOY_WRAPPER
    assert row["script"] == RETIRED
    assert WRAPPER == row["cron_job"] + ".py"


# ── --status: the wrapper's own failure mode + the retired copy (t_95eb9f15) ─
#
# `copy:` stays on purpose. A host that has not re-run this installer yet is
# still running the `cp`-ed file, and that line — with the doctor's
# `copy-drifted` row behind it — is what tells the operator to re-run it. Once
# they have, the same line settles on `not-a-copy`: there is nothing left to
# compare, which is the point of the card.

def test_status_says_not_a_copy_for_a_wrapper_install(tmp_path):
    """A correctly-installed wrapper has no deployed copy: `not-a-copy`, plus the
    target line naming the repo file it runs."""
    profile_home = tmp_path / "profile"
    proc, _log = _run(tmp_path, hermes_home=profile_home)
    assert proc.returncode == 0, proc.stderr

    proc, _log = _run(tmp_path, args=("--status",), hermes_home=profile_home,
                      log_name="cron_stub_status.log")
    assert proc.returncode == 0, proc.stderr
    assert "copy:     not-a-copy" in proc.stdout, proc.stdout
    assert "liveness:" in proc.stdout
    assert f"runs {POLLER}" in proc.stdout, proc.stdout


def test_status_warns_about_a_copy_the_old_installer_left(tmp_path):
    """The t_95eb9f15 section, carried over: the stale leftover is named, the
    disagreement is spelled out, and the one installer that fixes it is."""
    profile_home = tmp_path / "profile"
    proc, _log = _run(tmp_path, hermes_home=profile_home)
    assert proc.returncode == 0, proc.stderr
    leftover = profile_home / "scripts" / RETIRED
    leftover.write_text("# the Sep-29 build, stamping nothing\n")

    proc, _log = _run(tmp_path, args=("--status",), hermes_home=profile_home,
                      log_name="cron_stub_status2.log")
    assert proc.returncode == 0, proc.stderr
    assert "copy:     drifted" in proc.stdout, proc.stdout
    assert "NOT the repo copy" in proc.stdout
    assert "re-run scripts/install_dep_watcher.sh" in proc.stdout
    assert "leftover:" in proc.stdout, proc.stdout

    # Re-running clears BOTH lines: the file goes, and the answer settles.
    proc, _log = _run(tmp_path, hermes_home=profile_home,
                      log_name="cron_stub_reinstall.log")
    assert proc.returncode == 0, proc.stderr
    proc, _log = _run(tmp_path, args=("--status",), hermes_home=profile_home,
                      log_name="cron_stub_status3.log")
    assert "copy:     not-a-copy" in proc.stdout, proc.stdout
    assert "leftover:" not in proc.stdout


def test_status_warns_when_the_baked_target_no_longer_exists(tmp_path):
    """The wrapper shape's own failure mode (t_accbc5da): the repo path is baked
    at install time, so moving or deleting the checkout leaves the stub dangling
    and the job fails on its next tick. --status has to say THAT, and say the
    fix, rather than reporting a healthy-looking wrapper."""
    profile_home = tmp_path / "profile"
    proc, _log = _run(tmp_path, hermes_home=profile_home)
    assert proc.returncode == 0, proc.stderr
    stub = profile_home / "scripts" / WRAPPER
    text = stub.read_text()
    moved = str(tmp_path / "deleted-checkout" / "scripts" / RETIRED)
    stub.write_text(text.replace(f"# HSCC-TARGET: {POLLER}",
                                 f"# HSCC-TARGET: {moved}")
                    .replace(f'TARGET = "{POLLER}"', f'TARGET = "{moved}"'))

    proc, _log = _run(tmp_path, args=("--status",), hermes_home=profile_home,
                      log_name="cron_stub_dangling.log")
    assert proc.returncode == 0, proc.stderr
    assert "DANGLING" in proc.stdout, proc.stdout
    assert moved in proc.stdout
    assert "Re-run this installer" in proc.stdout, proc.stdout

    # And the stub itself is loud about it rather than exiting 0 on nothing:
    # run history has to carry the reason, not just the failure.
    run = subprocess.run([sys.executable, str(stub)], capture_output=True,
                         text=True, timeout=60)
    assert run.returncode == 2, run.stdout
    assert "tree this stub was installed from is gone" in run.stderr, run.stderr
    assert "install_dep_watcher.sh" in run.stderr, run.stderr


def test_status_reports_without_installing_anything(tmp_path):
    """--status is a read: rc 0 on an uninstalled host, the paths printed, and
    not one cron mutation."""
    profile_home = tmp_path / "profile"
    proc, log = _run(tmp_path, args=("--status",), hermes_home=profile_home)
    assert proc.returncode == 0, proc.stderr
    assert "NOT REGISTERED" in proc.stdout
    assert "wrapper:" in proc.stdout and "MISSING" in proc.stdout
    assert "copy:" in proc.stdout and "liveness:" in proc.stdout
    assert "cron create" not in log and "cron remove" not in log
    assert not (profile_home / "scripts" / WRAPPER).exists()


def test_status_names_a_stub_this_installer_did_not_write(tmp_path):
    """A file at the wrapper path that carries no GENERATED marker is not
    evidence of a working install — saying `NOT GENERATED` beats claiming the
    install is healthy, and beats the `MISSING` line that would be a lie."""
    profile_home = tmp_path / "profile"
    scripts = profile_home / "scripts"
    scripts.mkdir(parents=True)
    (scripts / WRAPPER).write_text("#!/usr/bin/env python3\nprint('hand written')\n")
    proc, _log = _run(tmp_path, args=("--status",), hermes_home=profile_home)
    assert proc.returncode == 0, proc.stderr
    assert "NOT GENERATED" in proc.stdout, proc.stdout


def test_unknown_argument_is_refused_rather_than_installing(tmp_path):
    """A typo must not silently re-register the cron job: the old script fell
    through to the install path for ANY argument."""
    profile_home = tmp_path / "profile"
    proc, log = _run(tmp_path, args=("--statys",), hermes_home=profile_home)
    assert proc.returncode == 2
    assert "unknown argument" in proc.stderr and "--status" in proc.stderr
    assert "cron create" not in log


def test_the_stub_keeps_the_checkout_module_winning(tmp_path):
    """The reason the stub is allowed to point at a checkout at all (t_accbc5da).

    ``dep_pr_watcher.py`` resolves ``hscc_daemon/cron_watchers.py``
    sibling-then-deployed-plugin (``_stamp_module``, t_77db1513), so running it
    from the checkout makes the CHECKOUT's module win — which is what makes a
    wrapper install strictly better than a copy here: the job stops stamping
    through the deployed plugin's older release copy. This proves the chain end
    to end through the generated stub, with a deployed-plugin ``cron_watchers``
    planted in the fake home that would win if the resolution order ever flipped
    (it stamps a different payload and leaves a sentinel).

    The pass is a real idle pass: PATH is scrubbed so ``gh`` is absent,
    ``list_review_prs`` swallows the OSError and returns [], and HOME points at
    the sandbox — so the stamp lands under tmp, never under the operator's
    ~/.hscc."""
    profile_home = tmp_path / "profile"
    proc, _log = _run(tmp_path, hermes_home=profile_home)
    assert proc.returncode == 0, proc.stderr
    stub = profile_home / "scripts" / WRAPPER

    home = tmp_path / "home"
    decoy = home / ".hermes" / "plugins" / "hscc_daemon"
    decoy.mkdir(parents=True)
    sentinel = tmp_path / "decoy-stamped.txt"
    (decoy / "cron_watchers.py").write_text(
        "def stamp(*a, **k):\n"
        f"    open({str(sentinel)!r}, 'w').write('decoy')\n"
        "    return True\n\n"
        "def stamp_failure(*a, **k):\n"
        "    return stamp(*a, **k)\n"
    )

    env = dict(os.environ)
    env["HOME"] = str(home)
    env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"   # no gh -> idle pass
    for name in ("HSCC_DIR", "HERMES_HOME", "HSCC_KANBAN_BOARD"):
        env.pop(name, None)
    run = subprocess.run([sys.executable, str(stub)], capture_output=True,
                         text=True, env=env, cwd=str(tmp_path), timeout=120)
    assert run.returncode == 0, run.stdout + run.stderr

    stamp_file = home / ".hscc" / "state" / "dep_pr_watcher.json"
    assert stamp_file.is_file(), (
        "the idle pass must stamp through the checkout's cron_watchers; "
        f"stdout={run.stdout!r} stderr={run.stderr!r}")
    import json
    stamped = json.loads(stamp_file.read_text())
    assert stamped.get("cron_job") == "hscc-dep-watcher", stamped
    assert stamped.get("idle") is True, stamped
    assert not sentinel.exists(), (
        "the deployed plugin's cron_watchers stamped — the sibling-first "
        "resolution order (t_77db1513) has regressed, and the job is once more "
        "running the release copy's detector instead of git's")


def test_generated_stub_is_valid_python_and_bakes_no_relative_path(tmp_path):
    """A stub with a syntax error fails at 08:00 with a traceback nobody reads,
    and a relative baked path resolves against cron's cwd, not the repo's."""
    profile_home = tmp_path / "profile"
    proc, _log = _run(tmp_path, hermes_home=profile_home)
    assert proc.returncode == 0, proc.stderr
    stub = (profile_home / "scripts" / WRAPPER).read_text()
    compile(stub, str(profile_home / "scripts" / WRAPPER), "exec")
    baked = re.findall(r'^TARGET = "(.*)"$', stub, re.M)
    assert len(baked) == 1 and os.path.isabs(baked[0]), baked
    # The HSCC-TARGET marker --status reads must agree with what runs.
    assert f"# HSCC-TARGET: {baked[0]}" in stub


# ── t_b5f68a1f: TARGET resolution + the stub's own hscc_daemon resolver ────
#
# The incident: hscc-dep-watcher failed 10 consecutive 08:00 passes with
# ModuleNotFoundError: hscc_daemon. Chain: the cron shell has no PYTHONPATH
# (only the daemon's launchd plist sets it), the stub put only the target's
# scripts/ dir on sys.path, and the TARGET file was the live checkout's —
# which predated the self-locate fix that IS on main (4ba2764c4d, #1016).
# Merged-not-live: the fix shipped in a brew release while the checkout the
# stub pointed at was never pulled. Two closures, both pinned here:
#   1. TARGET prefers the BREW tree (versioned, moves with `brew upgrade`);
#   2. the STUB resolves hscc_daemon itself, so even a stale target — one
#      predating its own fix — cannot crash on the import again.

def _fake_bin(tmp_path, name, body):
    """Plant an executable `name` in a fresh bin dir; return the dir."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    exe = bin_dir / name
    exe.write_text(body)
    exe.chmod(0o755)
    return bin_dir


def test_target_prefers_the_brew_tree(tmp_path):
    """brew --prefix hscc resolving to a tree that ships scripts/ => the stub
    bakes THAT watcher, not the invoking checkout's. Live automation runs
    installed code; the dev checkout drifts mid-edit and lags merged fixes."""
    prefix = tmp_path / "brewprefix"
    brew_watcher = prefix / "libexec" / "hscc" / "scripts" / RETIRED
    brew_watcher.parent.mkdir(parents=True)
    (prefix / "libexec" / "hscc" / "hscc_daemon").mkdir()
    brew_watcher.write_text(open(POLLER, encoding="utf-8").read())
    bin_dir = _fake_bin(tmp_path, "brew",
                        f"#!/bin/sh\necho '{prefix}'\n")

    profile_home = tmp_path / "profile"
    proc, _log = _run(tmp_path, hermes_home=profile_home, path_extra=bin_dir)
    assert proc.returncode == 0, proc.stderr
    stub = (profile_home / "scripts" / WRAPPER).read_text()
    assert f"# HSCC-TARGET: {brew_watcher}" in stub, stub
    assert f'TARGET = "{brew_watcher}"' in stub


def test_target_falls_back_to_the_checkout(tmp_path):
    """No usable brew tree (formula absent, or older than the scripts/
    layout): the checkout is a legitimate target — with the stub resolver
    below, it no longer needs a PYTHONPATH to work."""
    # brew exists but knows no hscc prefix (what `brew --prefix hscc` does on
    # an uninstallable/unknown formula: empty stdout, non-zero).
    bin_dir = _fake_bin(tmp_path, "brew", "#!/bin/sh\nexit 1\n")
    profile_home = tmp_path / "profile"
    proc, _log = _run(tmp_path, hermes_home=profile_home, path_extra=bin_dir)
    assert proc.returncode == 0, proc.stderr
    stub = (profile_home / "scripts" / WRAPPER).read_text()
    assert f"# HSCC-TARGET: {POLLER}" in stub, stub


def test_generated_stub_carries_the_plugins_fallback(tmp_path):
    """The stub's resolver: baked PLUGINS + both roots loop, target-tree
    precedence stated, and HSCC-PLUGINS readable by future tooling."""
    profile_home = tmp_path / "profile"
    proc, _log = _run(tmp_path, hermes_home=profile_home)
    assert proc.returncode == 0, proc.stderr
    stub = (profile_home / "scripts" / WRAPPER).read_text()
    assert re.search(r'^# HSCC-PLUGINS: /', stub, re.M), stub
    assert 'PLUGINS = "' in stub
    assert ("for _root in (PLUGINS, os.path.dirname(os.path.dirname(TARGET))):"
            in stub)
    # Precedence law (t_77db1513): the target's tree must END UP first, so
    # PLUGINS must be inserted FIRST (each insert(0, ...) outranks the last).
    assert stub.index("for _root in (PLUGINS,") < stub.index(
        "sys.path.insert(0, _root)")


_FAKE_KANBAN_DB = '''"""hermes_cli.kanban_db stand-in: records every board write to a sentinel."""
import json
from contextlib import contextmanager

REC = {rec!r}


def _log(event, **kw):
    with open(REC, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(dict(event=event, **kw)) + "\\n")


class _Conn:
    def execute(self, stmt, params=None):
        _log("execute", stmt=str(stmt), params=list(params or []))

    def commit(self):
        _log("commit")


_CONN = _Conn()


def connect(*, db_path=None, board=None):
    """Explicit test-lib marker: ensure_cards rebinds connect_closing from
    hermes_cli.kanban_db_connect UNLESS the injected lib already sets
    `connect` — that real shim opens real files and belongs to no sandbox.
    Nothing here should ever call this."""
    raise AssertionError("the injected kanban_db must keep its own door")


@contextmanager
def connect_closing(*, board=None):
    _log("connect", board=board)
    yield _CONN


def create_task(conn, *, title, body, assignee, created_by, session_id,
                idempotency_key, board=None):
    _log("create_task", title=title, assignee=assignee,
         created_by=created_by, session_id=session_id,
         idempotency_key=idempotency_key, board=board)
    return "t_fake0001"
'''

# The pre-fix stub, verbatim in shape: script dir on sys.path, nothing else.
# This is what ran on the host for the 10 failed passes.
_OLD_STUB = '''#!/usr/bin/env python3
import os
import runpy
import sys
TARGET = {target!r}
sys.path.insert(0, os.path.dirname(TARGET))
sys.argv[0] = TARGET
runpy.run_path(TARGET, run_name="__main__")
'''


def test_stub_end_to_end_with_empty_pythonpath_creates_the_card(tmp_path):
    """THE hermetic test (t_b5f68a1f): installer-generated stub, EMPTY
    PYTHONPATH, tmp HOME — run end-to-end (fake gh feeds one dep-bump PR) and
    assert ensure_cards' `from hscc_daemon import board_pin` resolves — via
    the STUB's resolver (faketree is a scripts/-only tree, so neither the
    target nor a cron-shell env can supply hscc_daemon) — and every live
    effect lands under tmp (AUDIT-12: fake gh, fake notifier binary, planted
    hermes_cli recording to a sentinel, stamps under <home>/.hscc).

    The negative control runs the PRE-FIX stub against the same tree and
    demands the original crash: without it, a passing positive could just
    mean this host happens to make hscc_daemon importable."""
    import json

    home = tmp_path / "home"

    # 1. faketree: a scripts-only tree (no hscc_daemon sibling). The current
    #    watcher's self-locate checks isdir(<root>/hscc_daemon) -> False here,
    #    exactly reproducing the live "target cannot resolve the package"
    #    shape without editing the real watcher.
    tree = tmp_path / "inst" / "scripts"
    tree.mkdir(parents=True)
    shutil.copy(POLLER, tree / RETIRED)
    shutil.copy(INSTALLER, tree / "install_dep_watcher.sh")

    # 2. The deployed payload — the resolver's fallback root.
    plugins = home / ".hermes" / "plugins" / "hscc_daemon"
    plugins.parent.mkdir(parents=True)
    shutil.copytree(os.path.join(REPO, "hscc_daemon"), plugins,
                    ignore=shutil.ignore_patterns("__pycache__"))

    # 3. hermes_cli (the runtime package the poller imports) is planted under
    #    the watcher's ~/.hermes/hermes-agent self-locate path IN THE FAKE
    #    HOME, so card creation records to a sentinel and never opens a real
    #    board db.
    hk = home / ".hermes" / "hermes-agent" / "hermes_cli"
    hk.mkdir(parents=True)
    (hk / "__init__.py").write_text("")
    rec = tmp_path / "kb_calls.jsonl"
    (hk / "kanban_db.py").write_text(
        _FAKE_KANBAN_DB.format(rec=str(rec)))

    # 4. Fake gh (one labelled PR with the owner reviewer) and a fake
    #    notifier binary (the desktop delivery's only external process) —
    #    the two processes a card-creating pass would otherwise run live.
    #    The notifier fake is named for what desktop.py resolves via
    #    shutil.which on darwin; a stub on PATH swallows the delivery.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        "echo '[{\"number\":123,"
        "\"title\":\"chore(deps): runtime bump - hermes-agent v1.0.2 -> v1.0.8\","
        "\"url\":\"https://github.com/pom11/hscc/pull/123\","
        "\"reviewRequests\":[{\"login\":\"pom11\"}]}]'\n")
    gh.chmod(0o755)
    notify = tmp_path / "notify.log"
    notifier_name = "osascript" if sys.platform == "darwin" else "notify-send"
    notifier = bin_dir / notifier_name
    notifier.write_text(
        '#!/bin/sh\n'
        f'printf \'notifier %s\\n\' "$*" >> "{notify}"\n'
        "exit 0\n")
    notifier.chmod(0o755)

    # 5. Install FROM the faketree (same _run shape as every test above: the
    #    venv hermes stub swallows the cron registration).
    venv_bin = home / ".hermes" / "hermes-agent" / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    hs = venv_bin / "hermes"
    hs.write_text("#!/usr/bin/env bash\nexit 0\n")
    hs.chmod(0o755)
    env = {
        "HOME": str(home),
        "PATH": f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    inst = subprocess.run(
        ["bash", str(tree / "install_dep_watcher.sh")],
        capture_output=True, text=True, env=env, cwd=str(tmp_path),
        timeout=60)
    assert inst.returncode == 0, inst.stdout + inst.stderr
    stub = home / ".hermes" / "scripts" / WRAPPER
    stub_text = stub.read_text()
    assert f'# HSCC-TARGET: {tree / RETIRED}' in stub_text
    expected_plugins = 'PLUGINS = "%s"' % (home / ".hermes" / "plugins")
    assert expected_plugins in stub_text

    run_env = dict(env)  # NO PYTHONPATH key anywhere: the cron shell's shape.
    assert "PYTHONPATH" not in run_env

    # 6. Negative control — the ORIGINAL failure, on this exact tree.
    old = tmp_path / "pre_fix_stub.py"
    old.write_text(_OLD_STUB.format(target=str(tree / RETIRED)))
    neg = subprocess.run([sys.executable, str(old)], cwd="/", env=run_env,
                         capture_output=True, text=True, timeout=120)
    assert neg.returncode != 0, neg.stdout + neg.stderr
    assert "No module named 'hscc_daemon'" in neg.stderr, neg.stderr

    # 7. The fixed chain: same env, generated stub, full pass.
    run = subprocess.run([sys.executable, str(stub)], cwd="/", env=run_env,
                         capture_output=True, text=True, timeout=180)
    assert run.returncode == 0, run.stdout + run.stderr
    assert "PR #123" in run.stdout, run.stdout

    calls = [json.loads(line) for line in rec.read_text().splitlines()]
    by_event = {}
    for c in calls:
        by_event.setdefault(c["event"], []).append(c)
    assert by_event["connect"][0]["board"] == "hscc", calls
    task = by_event["create_task"][0]
    assert task["title"] == "verify runtime dep bump — PR #123", task
    assert task["idempotency_key"] == "dep-check-pr-123", task
    assert task["assignee"] == "backend-engineer", task
    assert by_event["commit"], "the pass must commit its own writes"
    # workspace UPDATE rides the same connection (worktree pin).
    assert any("worktree" in c["stmt"] for c in by_event["execute"]), calls

    # The GAP-B-4 pass stamp: non-idle, ok, through the PLANTED payload
    # (faketree has no cron_watchers — candidate 2, the plugins fallback).
    stamp_file = home / ".hscc" / "state" / "dep_pr_watcher.json"
    assert stamp_file.is_file(), run.stderr
    stamped = json.loads(stamp_file.read_text())
    assert stamped.get("idle") is False and stamped.get("cards") == 1, stamped

    # Desktop delivery fired — into the FAKE notifier, not the operator's.
    assert notify.is_file() and "HSCC dep-check" in notify.read_text()
