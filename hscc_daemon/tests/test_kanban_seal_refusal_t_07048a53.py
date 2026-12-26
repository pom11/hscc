"""Law: the hermetic kanban seal guards the REAL create doors (t_07048a53).

Reviewer rework (PR #1111 CHANGES): the first cut carried its own guard AND
its own fake card-create — it proved only itself; a real unsealed rig would
still have leaked. The seal now lives in ``kanban_seal.py``, installed
AUTOUSE over the two paths a card actually gets created through (root
``conftest.py::_kanban_seal``):

  (a) the ``hermes kanban … create`` SUBPROCESS, through the real
      ``subprocess`` module global, with the rules reading the CHILD ENV the
      exec would inherit;
  (b) any direct ``sqlite3.connect`` to a ``kanban.db`` under the live root —
      the door ``hermes_cli.kanban_db`` writes through, the door the
      15-card incident actually used.

The refusal arms below aim at a SYNTHETIC live root (the fork's own idiom:
``install(live_root=…)``); nothing here ever aims a write at the operator's
real ``~/.hermes``, so a guard regression cannot become a real leak. The
non-vacuity arms are the real thing: a real ``hermes`` CLI child landing a
card in a sandbox (spawn door) and a real
``hermes_cli.kanban_db_connect.connect_closing`` opening a sandbox board
(connect door) — both mac legs; CI carries no Hermes and they skip.
"""

import importlib.util
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

# --------------------------------------------------------------------------- #
# the installed seal — the same instance the root conftest's autouse carries
# --------------------------------------------------------------------------- #

def _load_kanban_seal():
    """Load repo-root ``kanban_seal.py`` under the conftest's shared key.

    Byte-identical recipe and ``sys.modules`` key as the root conftest's
    ``_load_kanban_seal`` (leg dirs are not importable packages, so the
    recipe is mirrored, not imported) — first loader wins, exactly one
    instance exists either way. That collection-time module import runs
    BEFORE any fixture, so it cannot itself prove the install; the install
    proof is ``test_autouse_seal_installed_on_both_real_doors``, which
    fails LOUD (missing marker) the moment the autouse stops applying —
    a silently-unapplied guard is the failure class this file exists for.
    """
    if "hscc_kanban_seal" not in sys.modules:
        path = Path(__file__).resolve().parents[2] / "kanban_seal.py"
        spec = importlib.util.spec_from_file_location("hscc_kanban_seal", path)
        if spec is None or spec.loader is None:
            raise ImportError(f"kanban_seal.py not loadable at {path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["hscc_kanban_seal"] = mod       # first, for self-imports
        spec.loader.exec_module(mod)
    return sys.modules["hscc_kanban_seal"]


ks = _load_kanban_seal()


def _synthetic_live(tmp_path):
    """An 'account' home + .hermes — structurally the operator's tree,
    never located in it (the fork's own test idiom)."""
    return tmp_path / "account" / ".hermes"


# --------------------------------------------------------------------------- #
# pure rule tables — CI-green (no Hermes, no spawn, no connect)
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("argv,env,expect", [
    pytest.param(
        ["hermes", "kanban", "--board", "hscc", "create", "title", "--json"],
        {"HERMES_KANBAN_HOME": "SANDBOX_ROOT"},
        None, id="sandbox-home-pin-free"),
    pytest.param(
        ["hermes", "kanban", "create", "t", "--json"],
        {"HERMES_KANBAN_DB": "SANDBOX_DB"},
        None, id="sandbox-db-pin-free"),
    pytest.param(
        ["/opt/homebrew/bin/hermes", "kanban", "create", "t"],
        {"HOME": "SANDBOX"},
        None, id="abs-hermes-sandbox-home-free"),
    pytest.param(
        ["hermes", "kanban", "--board", "hscc", "create", "t"],
        {"HERMES_KANBAN_DB": "LIVE_DB"},
        "kanban DB pin", id="live-db-pin-refused"),
    pytest.param(
        ["hermes", "kanban", "--board", "hscc", "create", "t"],
        {"HERMES_KANBAN_HOME": "LIVE"},
        "requested kanban root", id="live-root-pin-refused"),
    pytest.param(
        ["hermes", "kanban", "create", "t"],
        {"HOME": "LIVE_PARENT"},
        "HOME default", id="home-default-refused"),
    # F2 (r2 review): the reviewer's probe-proven bypass shape — a
    # dispatched-worker env with the kanban pins stripped but HERMES_HOME
    # still under the live root; get_default_hermes_root maps the
    # <root>/profiles/<p> spelling to <live> and the card lands live.
    pytest.param(
        ["hermes", "kanban", "create", "t"],
        {"HOME": "SANDBOX", "HERMES_HOME": "LIVE_PROFILES"},
        "HERMES_HOME default", id="live-hermes-home-profiles-refused"),
    pytest.param(
        ["hermes", "kanban", "create", "t"],
        {"HOME": "SANDBOX", "HERMES_HOME": "SANDBOX_HERMES_HOME"},
        None, id="sandbox-hermes-home-free"),
    # r3 (PR #1111 send-back): the real resolver lets HERMES_HOME WIN over
    # HOME, so a dispatched child with HERMES_HOME under tmp and the real
    # account HOME — every dispatched worker — must stay free. The HOME
    # default is consulted ONLY when HERMES_HOME is empty.
    pytest.param(
        ["hermes", "kanban", "create", "t"],
        {"HOME": "LIVE_PARENT", "HERMES_HOME": "SANDBOX_HERMES_HOME"},
        None, id="hermes-home-set-wins-over-real-home-free"),
    pytest.param(
        ["hermes", "kanban", "--board", "hscc", "show", "t_1"],
        {"HOME": "LIVE_PARENT"},
        None, id="non-create-verb-free"),
    pytest.param(
        ["hermes", "gateway", "start"],
        {"HOME": "LIVE_PARENT"},
        None, id="not-kanban-free-spawn-guard-owns-it"),
    pytest.param(
        ["python3", "-c", "print('create kanban')"],
        {"HOME": "LIVE_PARENT"},
        None, id="incidental-words-free"),
    pytest.param(
        ["python3", "-m", "hermes_cli.main", "kanban", "create", "t"],
        {"HOME": "LIVE_PARENT"},
        "HOME default", id="module-form-refused"),
])
def test_spawn_reason_table(tmp_path, argv, env, expect):
    live = _synthetic_live(tmp_path)
    subst = {"LIVE": str(live), "LIVE_PARENT": str(live.parent),
             "LIVE_DB": str(live / "kanban.db"), "SANDBOX": str(tmp_path),
             "LIVE_PROFILES": str(live / "profiles" / "rig"),
             "SANDBOX_HERMES_HOME": str(tmp_path / "sandbox" / ".hermes"),
             "SANDBOX_ROOT": str(tmp_path / "sandbox" / ".hermes"),
             "SANDBOX_DB": str(tmp_path / "sandbox" / "kanban.db")}
    env = {k: subst.get(v, v) for k, v in env.items()}
    reason = ks.spawn_reason(argv, env, live)
    if expect is None:
        assert reason is None
    else:
        assert expect in reason
        # The law is a NAMED, two-path refusal: what was attempted and
        # where live is, both resolved, in the message.
        assert str(live) in reason and "KANBAN SEAL" in reason


@pytest.mark.parametrize("target,blocked", [
    pytest.param("kanban.db", True, id="live-kanban-db"),
    pytest.param("kanban.db-wal", True, id="live-kanban-wal"),
    pytest.param("kanban/boards/hscc/kanban.db", True, id="live-named-board"),
    pytest.param("state.db", False, id="live-state-db-free-tight-rule"),
])
def test_connect_reason_table(tmp_path, target, blocked):
    live = _synthetic_live(tmp_path)
    assert (ks.connect_reason(str(live / target), live) is not None) == blocked
    # The same names anywhere in a sandbox stay free.
    assert ks.connect_reason(str(tmp_path / "sandbox" / target), live) is None


def test_connect_reason_uri_form_refused():
    """The read-only door (``file:…?mode=ro``, kanban_live._open_ro style)
    is the same connect global — sealed the same."""
    live = _synthetic_live(Path("/SYNTH"))   # pure: nothing resolves for real
    reason = ks.connect_reason(f"file:{live / 'kanban.db'}?mode=ro", live)
    assert reason is not None and str(live) in reason


def test_bare_home_defaults_to_account_root():
    """A child env with NO HOME resolves ``~`` through pwd — the ACCOUNT
    root — which is what the autouse seal (installed at the real live
    root) refuses. Asserted against the real live root as the ONLY
    argument: pure, nothing spawned, nothing written."""
    reason = ks.spawn_reason(["hermes", "kanban", "create", "t"], {},
                             ks.live_hermes_root())
    assert reason is not None and "bare-HOME default" in reason
    # …and the same pure check against a synthetic root sees nothing live
    # (the bare-HOME target is a fixed account path, not the injected one):
    assert ks.spawn_reason(["hermes", "kanban", "create", "t"], {},
                           _synthetic_live(Path("/SYNTH"))) is None


def test_connect_reason_memory_forms_free():
    assert ks.connect_reason(":memory:", Path("/x/.hermes")) is None
    assert ks.connect_reason("", Path("/x/.hermes")) is None
    assert ks.connect_reason("file::memory:?cache=shared",
                             Path("/x/.hermes")) is None


# --------------------------------------------------------------------------- #
# the autouse install is real and stacked, not decorative
# --------------------------------------------------------------------------- #

def _chain_has_seal(fn, _depth=0):
    """True when some wrapper in this seam's chain is OURS (marker).

    Position-independent ON PURPOSE: the daemon leg re-installs the spawn
    guard ON TOP of this seal (``hscc_daemon/tests/conftest.py::_spawn_
    guard_live`` — measured), and spawn_guard's wrapper carries no chain
    pointer of its own — so the walk follows closure cells too (every
    wrapper family here closes over the base it wraps; the graphs are
    acyclic — each wrapper wraps strictly-earlier state). An identity
    check would break the day a leg stacks another wrapper.
    """
    if fn is None or _depth > 25:
        return False
    if getattr(fn, ks.SEALED_MARKER, False) is True:
        return True
    base = getattr(fn, "__base_wrapper__", None)
    if base is not None and _chain_has_seal(base, _depth + 1):
        return True
    for cell in getattr(fn, "__closure__", None) or ():
        try:
            inner = cell.cell_contents
        except ValueError:
            continue
        if callable(inner) and inner is not fn and _chain_has_seal(
                inner, _depth + 1):
            return True
    return False


def test_autouse_seal_installed_on_both_real_doors():
    """The live global seams carry the seal in their chain — and the
    spawn-guard rules still fire on top of it."""
    assert _chain_has_seal(subprocess.Popen), "seal not installed on Popen"
    assert _chain_has_seal(sqlite3.connect), "seal not installed on connect"
    # Stacking proof: the spawn-guard rules still fire (the outermost
    # wrapper may be the leg's own re-install — that is fine; what fails
    # here is a seal that silently REPLACED them, which no marker walk
    # would catch but this raise would).
    spawn_guard = sys.modules.get("hscc_spawn_guard")
    assert spawn_guard is not None, "root conftest did not load spawn_guard"
    with pytest.raises(spawn_guard.SpawnGuardViolation):
        subprocess.Popen(["launchctl", "list"])


def test_canary_install_never_calls_the_base(tmp_path):
    """install() with planted bases: refused shapes raise and the base is
    never reached; free shapes pass through; unguard restores exactly."""
    live = _synthetic_live(tmp_path)
    calls = []
    fake_sub = SimpleNamespace(Popen=lambda *a, **k: calls.append(("popen", a)))
    fake_sq = SimpleNamespace(connect=lambda *a, **k: calls.append(("connect", a)))
    unguard = ks.install(live_root=live, subprocess_target=fake_sub,
                         sqlite_target=fake_sq)
    try:
        with pytest.raises(ks.KanbanLiveRootRefusal, match=str(live)):
            fake_sub.Popen(["hermes", "kanban", "create", "t"],
                           env={"HOME": str(live.parent)})
        with pytest.raises(ks.KanbanLiveRootRefusal, match=str(live)):
            fake_sq.connect(str(live / "kanban.db"))
        fake_sub.Popen(["hermes", "kanban", "show", "t_1"],
                       env={"HOME": str(live.parent)})
        fake_sq.connect(str(tmp_path / "sandbox" / "kanban.db"))
        assert [c[0] for c in calls] == ["popen", "connect"]
    finally:
        unguard()
    # After unguard the planted bases are bare again — a forbidden shape
    # now REACHES the (canary) base, which is what "restored" proves.
    fake_sub.Popen(["hermes", "kanban", "create", "t"],
                   env={"HOME": str(live.parent)})
    assert len(calls) == 3


# --------------------------------------------------------------------------- #
# REAL-path refusals — through the global entry points the autouse guards,
# aimed at the SYNTHETIC live root (a guard regression cannot leak)
# --------------------------------------------------------------------------- #

def test_real_subprocess_run_refused_before_fork(tmp_path):
    """THE rework arm: a real ``subprocess.run`` of the incident's exact
    argv — a dispatched card-rig child, no kanban pin, HOME the live
    account home — dies at the named seal THROUGH the production entry
    point ``subprocess.run`` (which resolves the wrapped ``Popen`` global at
    call time), not a fake create. And the live tree is NEVER created: zero
    rows == zero file."""
    live = _synthetic_live(tmp_path)
    unguard = ks.install(live_root=live)   # stacked on the autouse's own
    try:
        with pytest.raises(ks.KanbanLiveRootRefusal, match="KANBAN SEAL"):
            subprocess.run(["hermes", "kanban", "--board", "hscc", "create",
                            "leak-probe", "--assignee", "rig", "--json"],
                           env={"HOME": str(live.parent),
                                "HERMES_KANBAN_TASK": "t_rig",
                                "HERMES_KANBAN_BOARD": "hscc"},
                           capture_output=True, text=True, timeout=60)
        assert not live.exists(), "the refusal left bytes behind"
    finally:
        unguard()


def test_real_sqlite_connect_refused_before_create(tmp_path):
    """Real global ``sqlite3.connect`` at a synthetic-live ``kanban.db``:
    refused, and the file a real connect would materialize does not
    exist."""
    live = _synthetic_live(tmp_path)
    unguard = ks.install(live_root=live)
    try:
        with pytest.raises(ks.KanbanLiveRootRefusal, match=str(live)):
            sqlite3.connect(str(live / "kanban.db"))
        assert not (live / "kanban.db").exists()
        assert not live.exists()
    finally:
        unguard()


# --------------------------------------------------------------------------- #
# REAL-path non-vacuity — the same doors, OPEN, on a mac leg (CI carries no
# Hermes; these are the suite's established real-runtime skip path)
# --------------------------------------------------------------------------- #

def _sealed_child_env(tmp_path):
    """Child env for a real hermes CLI run: sandbox HOME + board roots,
    worker pins stripped (the fork seal's shape, minimal here)."""
    import os

    root = tmp_path / "sealed"
    # Strip the dispatched-worker identity the fork's seal strips — a
    # HERMES_DELEGATED_CHILD_CONTEXT in the env makes the real CLI refuse
    # mutation ("delegate_task child contexts cannot mutate Kanban tasks")
    # before it ever reaches a board.
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("HERMES_KANBAN_", "HERMES_TENANT"))
           and k != "HERMES_DELEGATED_CHILD_CONTEXT"}
    env["HOME"] = str(root / "home")
    env["HERMES_HOME"] = str(root / "home" / ".hermes")
    env["HERMES_KANBAN_HOME"] = str(root / "home" / ".hermes")
    env["HERMES_KANBAN_DB"] = str(root / "home" / ".hermes" / "kanban.db")
    (root / "home").mkdir(parents=True, exist_ok=True)
    return env, root / "home" / ".hermes"


def test_real_hermes_cli_card_lands_in_sandbox(tmp_path):
    """Spawn door, non-vacuity: a REAL hermes CLI child creating a card
    under the sealed env RUNS (the guard passes it) and the row lands in
    the SANDBOX board — read back through the still-sealed global
    ``sqlite3.connect``. Proves the reworked guard closes the live root and
    not the suite."""
    import shutil

    hermes = shutil.which("hermes")
    if not hermes:
        pytest.skip("no hermes CLI on this host — mac-leg case (CI skips)")
    env, kanban_root = _sealed_child_env(tmp_path)
    title = "seal-probe-real-card"
    proc = subprocess.run(
        [hermes, "kanban", "create", title, "--assignee", "seal-probe",
         "--json"],
        env=env, capture_output=True, text=True, timeout=300)
    if proc.returncode != 0 and (
            "dependency environment" in (proc.stderr or "")
            or "hermes pm repair" in (proc.stderr or "")):
        # A REACHED hermes refusing to bootstrap its runtime for a fresh
        # data root is a host-runtime fact, not the guard — a seal-blocked
        # spawn never returns a code at all (it raises
        # KanbanLiveRootRefusal before the fork). Same skip family as the
        # no-hermes one above.
        pytest.skip(f"host hermes cannot bootstrap a sandbox data root: "
                    f"{(proc.stderr or '').strip()[-160:]}")
    assert proc.returncode == 0, (
        f"real hermes create failed rc={proc.returncode}: "
        f"{(proc.stderr or proc.stdout or '')[-400:]}")
    boards = sorted(kanban_root.rglob("kanban.db"))
    assert boards, f"real hermes wrote no board under {kanban_root}"
    found = False
    for board in boards:
        with sqlite3.connect(f"file:{board}?mode=ro", uri=True) as conn:
            rows = conn.execute(
                "SELECT title FROM tasks WHERE title = ?", (title,)).fetchall()
        found = found or bool(rows)
    assert found, "real hermes create did not land its row in any sandbox board"


def test_real_kanban_library_door_open_sandbox_refused_live(tmp_path):
    """Connect door, both directions through the REAL hermes library:
    ``hermes_cli.kanban_db_connect.connect_closing`` opens a sandbox board
    (a real handle, a real row), and the same library door aimed at a
    synthetic-live ``kanban.db`` is refused BY NAME — the incident's own
    shape (a direct library write), now dying at the seal."""
    kb_connect = pytest.importorskip("hermes_cli.kanban_db_connect",
                                     reason="mac-leg case (CI skips)")
    if not hasattr(kb_connect, "connect_closing"):
        pytest.skip("hermes build without connect_closing — mac-leg case")

    sandbox_db = tmp_path / "sandbox" / "kanban.db"
    # connect_closing is a CONTEXT MANAGER (the name is the closing
    # promise) — entering opens the real door, exiting closes it.
    with kb_connect.connect_closing(db_path=sandbox_db) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS seal_probe (t TEXT)")
        conn.execute("INSERT INTO seal_probe VALUES (?)", ("landed",))
        conn.commit()

    live = _synthetic_live(tmp_path)
    unguard = ks.install(live_root=live)
    try:
        with pytest.raises(ks.KanbanLiveRootRefusal, match="KANBAN SEAL"):
            with kb_connect.connect_closing(db_path=live / "kanban.db"):
                pass
        # Zero rows == zero BOARD FILE. hermes' own door mkdir's the
        # parent and drops a ``kanban.db.init.lock`` before it hands the
        # path to sqlite3.connect — the seal catches the CONNECT, so
        # nothing board-shaped (db / -wal / -shm) may exist.
        assert not (live / "kanban.db").exists()
        assert not [p for p in live.rglob("kanban.db*")
                    if p.suffix not in (".lock",)]
    finally:
        unguard()
