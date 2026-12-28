"""Hermeticity guard for scripts/tests (GAP-B-4, t_87663869).

``dep_pr_watcher.main()`` and ``escalate_watcher_run.main()`` now stamp every
pass through ``hscc_daemon.state.write_state`` — and ``state.STATE_DIR`` is a
module-level constant bound from HOME at IMPORT time, so a test that patches
HOME afterwards still writes the OPERATOR's live ``~/.hscc/state`` (the same
trap bootstrap's conftest documents for HERMES_HOME-derived constants).

Two redirects, per test, autouse:

  * ``hscc_daemon.state.STATE_DIR`` -> tmp, when the package is importable
    (the deployed-plugins case — this host, CI). Patched attribute is what
    write_state/read_state resolve at CALL time, so it wins over the import-
    time binding.
  * ``HOME`` -> tmp, always. Covers the other half: when the package import
    FAILS (a bare checkout, a faked sys.modules), cron_watchers falls back to
    loading state.py standalone — and a freshly loaded state.py derives
    STATE_DIR from HOME at load time. Redirecting HOME covers both orderings.

Individual tests that want their own stamp dir keep monkeypatching
``hscc_daemon.state.STATE_DIR`` themselves — monkeypatch runs after this
fixture's setup, so it wins.
"""

import os
import shutil
import sys
import tempfile

import pytest

# The scripts dir itself (bare imports: `import dep_pr_watcher`, and the
# scripts/../hscc_daemon sibling the watchers resolve via __file__). Tests in
# this dir used to insert it themselves; doing it here once keeps every module
# importable regardless of collection order.
_SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

# The repo root, so `hscc_daemon` resolves to the CHECKOUT (not only to a
# deployed ~/.hermes/plugins copy) for tests that assert against repo truth —
# the sibling path via __file__ already wins inside the watchers themselves.
_ROOT = os.path.dirname(_SCRIPTS)


@pytest.fixture(autouse=True)
def _watcher_stamps_cannot_reach_live_state(monkeypatch):
    """Redirect HOME + the canonical STATE_DIR into a throwaway tree."""
    sandbox = tempfile.mkdtemp(prefix="scripts-tests-state-")
    monkeypatch.setenv("HOME", sandbox)
    monkeypatch.delenv("HSCC_DIR", raising=False)
    try:
        from hscc_daemon import state as _st
        monkeypatch.setattr(_st, "STATE_DIR",
                            os.path.join(sandbox, ".hscc", "state"))
    except Exception:
        pass  # covered by the HOME redirect at standalone-load time
    yield os.path.join(sandbox, ".hscc", "state")
    # t_176572a3 (P0 disk incident): this fixture ran autouse for EVERY test
    # and never removed its sandbox — 434,623 ``scripts-tests-state-*``
    # folders had piled up in the temp dir. Remove exactly the directory
    # this fixture created (never anything pre-existing), keeping the
    # one-folder-per-test isolation semantics unchanged.
    shutil.rmtree(sandbox, ignore_errors=True)


@pytest.fixture(scope="session", autouse=True)
def _hermetic_kanban_home(tmp_path_factory):
    """Pin the KANBAN root so no test in this leg reaches the live boards dir.

    Same fence as ``hscc-project/conftest.py::_hermetic_kanban_home`` and the
    daemon leg's ``_hermetic_kanban_root``. This leg needs it because scripts
    like ``api_smoke.py`` resolve Hermes' real kanban library for board reads
    whenever a case does not inject a fake. Note the per-test HOME redirect
    above does NOT cover this: the board root ignores a HOME-only sandbox the
    same way it ignores a profile HERMES_HOME (below).

    WHY ``HERMES_KANBAN_HOME`` and not a sandboxed ``HERMES_HOME``/HOME: the
    board root is ``kanban_db.kanban_home()`` = that env, else
    ``get_default_hermes_root()`` — which maps a PROFILE-mode HERMES_HOME
    (exactly what a dispatched worker shell carries) back to the NATIVE home.
    So HERMES_HOME sandboxing does not fence boards; ``HERMES_KANBAN_HOME`` is
    the one override that wins regardless of profile layout.

    Deliberately NOT created: an absent root enumerates as "no boards", so an
    accidental read finds nothing instead of a half-seeded sandbox. The worker
    location pins are scrubbed too (they win over the root);
    scripts/run_tests.sh scrubs them at the runner level for the leg AND its
    children, this fixture is the in-suite floor for a direct
    ``pytest scripts/tests`` run, which has no runner.

    Doctrine (run_tests.sh, t_7e143e04): a test that newly FAILS with this pin
    armed was passing while reading the operator's live board — a test bug to
    fix here, never a reason to keep the pin.
    """
    root = str(tmp_path_factory.mktemp("kanban-home") / "kanban-root")
    saved = {k: os.environ.pop(k, None) for k in (
        "HERMES_KANBAN_HOME", "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD",
        "HERMES_KANBAN_WORKSPACES_ROOT", "HERMES_KANBAN_ATTACHMENTS_ROOT")}
    os.environ["HERMES_KANBAN_HOME"] = root
    # get_default_hermes_root memoises on (native_home, HERMES_HOME); clear it
    # so a test that patches HERMES_HOME cannot inherit an earlier root.
    # A sys.modules lookup, not try/import/except: the SAME shape the
    # hscc-api leg needs (its test_hermes_gap_single_posture guard makes ANY
    # `try: import hermes*` a red there), and the lookup is the same
    # behaviour — a module not yet imported has no memo (its first
    # get_default_hermes_root call reads the fenced env).
    _hc = sys.modules.get("hermes_constants")
    if _hc is not None:
        setattr(_hc, "_default_hermes_root_memo", None)
    yield root
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
