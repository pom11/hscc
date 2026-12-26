"""Hermetic kanban seal — the REFUSE clause, installed over the REAL create paths.

INCIDENT CLASS (15 ``cap-gate-*`` cards landed on the operator's live board
from one test run inside an hscc card rig): the reactive guards (board-pin
scrub, the no-live-leak audit) only bite when their patched primitive is the
one the write actually uses. This module is the proactive clause, ported from
the Hermes fork's hermetic-seal guard (``tests/_fixtures/kanban_seal.py``,
branch ``kanban-seal-*``) — but installed HERE as a suite autouse
(``conftest.py::_kanban_seal``), so it wraps the two paths a card actually
gets created through, not a stand-in:

  (a) THE SUBPROCESS DOOR — a ``hermes kanban … create`` argv handed to
      ``subprocess.Popen`` (``run``/``call``/``check_output``/``check_call``
      all route through that one module global). The rule reads the CHILD
      ENV the exec would inherit (the ``env=`` kwarg, else ``os.environ``):
      a requested ``HERMES_KANBAN_HOME`` root, a ``HERMES_KANBAN_DB`` pin,
      or — with no pin — the defaults ``get_default_hermes_root`` reads:
      a ``HERMES_HOME`` (profile-mode or custom-root pin), else the
      ``HOME`` default that carried the incident (HOME unset means the
      child resolves ``~`` via pwd: the account
      home) — any of them resolving under the live Hermes root is refused
      BEFORE the fork.

  (b) THE DIRECT-CONNECT DOOR — ``sqlite3.connect`` is where a card write
      actually materializes a board, whoever holds the door handle:
      ``hermes_cli.kanban_db.connect_closing()``, an hscc lib opening a
      board path, or a bare ``sqlite3.connect``. A connect whose resolved
      path is a ``kanban.db*`` file (db, -wal, -shm) under the live root
      raises :class:`KanbanLiveRootRefusal` before the connect. The rule
      is tight on purpose: only board files under the live root — other
      sqlite files (``state.db`` under any root, a board db anywhere in a
      sandbox) are exactly what a hermetic suite legitimately opens.

Both refusals name themselves (``KanbanLiveRootRefusal``) and both resolved
paths (the attempt's, and the live root's), before any filesystem write —
a rig that trips the seal reads the fix, not a stack.

The live root is the ACCOUNT home + ``.hermes``, resolved through pwd at
install time — a faked ``HOME`` deliberately does not move it (the fork's
semantics, ``hermes_constants.account_default_hermes_home``). Tests inject a
synthetic live root via ``install(live_root=…)`` and never aim an attempt at
the operator's real root.

Residual risk, stated plainly (mirrors ``spawn_guard.py``): a create argv
hidden inside a shell string (``os.system("hermes kanban create …")``) is
argv[0]=``sh`` and passes the argv clause; a child that outlives the test
spawns unguarded. Neither is a card the suite's own code wrote — the
incident this guards was a direct connect from the test process itself,
and door (b) catches that shape wherever it comes from.
"""

from __future__ import annotations

import os
import pwd
import shlex
import sqlite3
import subprocess
from pathlib import Path

#: The named guard error's stable prefix — assert/grep-stable across legs.
GUARD_PREFIX = "KANBAN SEAL"

#: Marker set on both wrappers so a pin can PROVE the autouse installed
#: (a silently-unapplied guard is the failure class this module exists for).
SEALED_MARKER = "_kanban_seal_installed"

# Board-path resolvers (hermes_cli/kanban_db.py `_board_path`): these env pins
# outrank the HOME default, so the refuse clause reads exactly these.
_KANBAN_HOME_VAR = "HERMES_KANBAN_HOME"
_KANBAN_DB_VAR = "HERMES_KANBAN_DB"


class KanbanLiveRootRefusal(RuntimeError):
    """A kanban path resolving under the live Hermes root was attempted.

    Raised by the Popen wrapper BEFORE the fork and by the connect wrapper
    BEFORE the connect — by construction no write has happened when this is
    raised. The message names both resolved paths.
    """


# --------------------------------------------------------------------------- #
# pure resolution helpers (ported verbatim from the fork's seal)
# --------------------------------------------------------------------------- #

def _resolved(value) -> Path:
    return Path(os.path.expanduser(os.path.expandvars(str(value)))).resolve(
        strict=False
    )


def _under(candidate: Path, parent: Path) -> bool:
    try:
        return candidate == parent or candidate.is_relative_to(parent)
    except (OSError, ValueError):
        return False


def _why(detail: str) -> str:
    return f"{GUARD_PREFIX}: {detail} (t_07048a53 — without this seal a test's " \
        "card create resolved under the live root landed 15 rows on the " \
        "operator's board)"


def live_hermes_root() -> Path:
    """The operator's live Hermes root — pwd-based, a fake HOME cannot move it."""
    try:
        home = pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:                       # uid without a passwd entry
        home = os.path.expanduser("~")
    return _resolved(Path(home) / ".hermes")


# --------------------------------------------------------------------------- #
# door (a): the hermes-kanban-create subprocess
# --------------------------------------------------------------------------- #

def _tokens(argv):
    if isinstance(argv, (str, bytes)):
        raw = argv if isinstance(argv, str) else os.fsdecode(argv)
        try:
            return shlex.split(raw)
        except ValueError:                 # unbalanced quotes — nothing execs
            return raw.split()
    if isinstance(argv, os.PathLike):
        return [os.fspath(argv)]
    return [os.fspath(t) if isinstance(t, os.PathLike) else str(t)
            for t in argv]


def _is_hermes_kanban_create(toks) -> bool:
    """True for ``hermes kanban … create …`` (wrapper or ``-m hermes_cli.*``).

    Mirrors ``spawn_guard._module_hermes_gateway``'s discrimination: identity
    FIRST (a hermes binary name or a hermes_cli module token), then the verb
    naming — so an unrelated argv carrying a literal "create kanban" string
    stays free.
    """
    prog = toks[0].rsplit("/", 1)[-1]
    identity = prog == "hermes" or any("hermes_cli" in t for t in toks)
    if not identity or "kanban" not in toks:
        return False
    return "create" in toks[toks.index("kanban") + 1:]


def _env_targets(env) -> list[tuple[str, Path]]:
    """What kanban path the child's env would write through, in resolver order.

    Same shape as the ported refuse clause: explicit pins first (production
    resolution lets them outrank the default), and the default pair only
    when neither pin is set — ``kanban_home()`` consults
    ``get_default_hermes_root`` ONLY then, and that resolver reads
    ``HERMES_HOME`` (F2, r2 review) or — ONLY when it is empty, never as a
    second target (r3: HERMES_HOME WINS, and a dispatched child always
    carries the real account HOME) — the ``HOME`` default. A profiles
    spelling ``<root>/profiles/<p>`` maps to ``<root>`` and an under-native-home
    spelling maps to the native home — in every branch the child's board
    root is ``HERMES_HOME`` itself, an ancestor of it, or the ``HOME``
    default, so naming the raw ``HERMES_HOME`` here closes the mapping
    cases from above. An unset HOME resolves ``~`` via pwd: the ACCOUNT
    home (pwd), exactly what an unsealed dispatched child walks onto.
    """
    targets = []
    requested = (env.get(_KANBAN_HOME_VAR) or "").strip()
    pin = (env.get(_KANBAN_DB_VAR) or "").strip()
    if requested:
        targets.append(("requested kanban root", _resolved(requested)))
    if pin:
        targets.append(("kanban DB pin", _resolved(pin)))
    if not requested and not pin:
        hermes_home = (env.get("HERMES_HOME") or "").strip()
        if hermes_home:
            # r3 (PR #1111 send-back): HERMES_HOME WINS in the real
            # resolver — HOME is consulted only when it is empty, and a
            # dispatched child always carries the real account HOME.
            # Reading both unconditionally refused every safe
            # HERMES_HOME-under-tmp child.
            targets.append(("HERMES_HOME default kanban root",
                            _resolved(hermes_home)))
        else:
            home = (env.get("HOME") or "").strip()
            if home:
                targets.append(("HOME default kanban root",
                                _resolved(home) / ".hermes"))
            else:
                targets.append(("bare-HOME default kanban root",
                                live_hermes_root()))
    return targets


def spawn_reason(argv, env, live_root: Path):
    """Return the named seal reason for a child spawn, or None if it is free.

    ``env`` is the CHILD env the exec would inherit — the ``env=`` kwarg, or
    ``None`` meaning the child inherits ``os.environ``. Pure: never execs,
    never touches the filesystem.
    """
    if argv is None:
        return None
    toks = _tokens(argv)
    if not toks or not _is_hermes_kanban_create(toks):
        return None
    child_env = os.environ if env is None else env
    for what, path in _env_targets(child_env):
        if _under(path, live_root):
            return _why(
                f"hermes kanban create whose {what} resolves to {path}, "
                f"under the live Hermes root {live_root}. Refusing before "
                "the fork — pin the child env at a sandbox root instead "
                "(HERMES_KANBAN_HOME / HERMES_KANBAN_DB under tmp_path)."
            )
    return None


# --------------------------------------------------------------------------- #
# door (b): the direct sqlite3.connect to a kanban.db
# --------------------------------------------------------------------------- #

def _connect_path(database) -> Path | None:
    """The FILE a ``sqlite3.connect(database)`` would open, or None.

    Handles the plain-path form and the ``file:`` URI form (``mode=ro``
    readers hand URIs to the same global — see ``kanban_live._open_ro``).
    ``:memory:`` and the empty-string temp-db form carry no file.
    """
    s = os.fspath(database) if isinstance(database, os.PathLike) else str(database)
    if not s or s == ":memory:" or s.startswith("file::memory:"):
        return None
    if s.startswith("file:"):
        s = s[len("file:"):]
        # A URI's target is everything before the '?' option list (any
        # //authority is absent for the file: form this suite uses).
        s = s.split("?", 1)[0]
    if not s:
        return None
    return _resolved(s)


def connect_reason(database, live_root: Path):
    """Return the named seal reason for a sqlite connect, or None if free.

    Tight on purpose (the reviewer's own wording): a ``kanban.db*`` file
    (db / -wal / -shm) resolving under the live root. Every other sqlite
    file is outside this seal's remit.
    """
    path = _connect_path(database)
    if path is None or not path.name.startswith("kanban.db"):
        return None
    if _under(path, live_root):
        return _why(
            f"sqlite3.connect to a kanban board file resolving to {path}, "
            f"under the live Hermes root {live_root}. Refusing before the "
            "connect — resolve the board at a sandbox root instead (the "
            "leg's hermetic kanban-home fixture pins one)."
        )
    return None


# --------------------------------------------------------------------------- #
# install — what the suite autouse applies
# --------------------------------------------------------------------------- #

def install(live_root=None, subprocess_target=None, sqlite_target=None):
    """Guard the two real kanban create doors for one test.

    Returns the undo callable (restores both originals). ``Popen`` is
    replaced because ``run``/``call``/``check_*`` look it up as a module
    global at CALL time, so one wrapper covers every entry point — the same
    argument ``spawn_guard.install`` makes, and this wrapper is installed
    ON TOP of that one (root ``conftest.py`` defines ``_kanban_seal`` after
    ``_spawn_guard``, and same-conftest autouse fixtures apply in definition
    order). The two rule sets are disjoint by argv family, so no spawn is
    ever claimed by both.

    ``live_root``/``subprocess_target``/``sqlite_target`` exist for the
    pins — a pin plants a canary base where the real work would sit, aimed
    at a SYNTHETIC live root, and never opens a handle on the operator's
    real board. The suite never passes them.
    """
    live = _resolved(live_root) if live_root is not None else live_hermes_root()
    st = subprocess if subprocess_target is None else subprocess_target
    sq = sqlite3 if sqlite_target is None else sqlite_target
    original_popen = st.Popen
    original_connect = sq.connect

    def guarded_Popen(argv, *args, **kwargs):
        reason = spawn_reason(argv, kwargs.get("env"), live)
        if reason is not None:
            raise KanbanLiveRootRefusal(reason)
        return original_popen(argv, *args, **kwargs)

    def guarded_connect(database, *args, **kwargs):
        reason = connect_reason(database, live)
        if reason is not None:
            raise KanbanLiveRootRefusal(reason)
        return original_connect(database, *args, **kwargs)

    for wrapper, base in ((guarded_Popen, original_popen),
                          (guarded_connect, original_connect)):
        wrapper.__module__ = getattr(base, "__module__", __name__)
        setattr(wrapper, SEALED_MARKER, True)
        # Chain pointer: some legs install their own wrappers ON TOP of
        # this one (hscc_daemon/conftest re-installs spawn_guard), so a pin
        # proves the seal is installed by WALKING, not by identity.
        wrapper.__dict__["__base_wrapper__"] = original_popen \
            if wrapper is guarded_Popen else original_connect

    guarded_Popen.__qualname__ = "guarded_Popen"
    guarded_connect.__qualname__ = "guarded_connect"
    st.Popen = guarded_Popen
    sq.connect = guarded_connect

    def unguard():
        st.Popen = original_popen
        sq.connect = original_connect

    return unguard
