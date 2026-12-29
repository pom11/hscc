"""gate.py — the one-writer dispatch gate (nested projects, part 2).

Design: ``docs/design/2026-12-24-nested-projects.md``. This is what runs when
the patched Hermes (carrier 0021, ``hermes_cli.kanban_dispatch_gate``) asks
hscc "may this card start?". The hook contract is
``gate(task, board) -> reason | None`` — a non-empty reason holds the card
READY (refused, not dropped); ``None`` lets it start.

The law this module owns:

* **Fast path.** The FIRST thing :meth:`Gate.check` does is
  :func:`card_lines.declares_text` — a card with no declaration line
  (valid or broken) returns ``None`` without touching the tree, the lock,
  or any board. This is load-bearing,
  not an optimisation: the 0021 boundary FAILS CLOSED on a raising hook, so
  any work done for an ordinary card would be a way to hold a card that the
  design says must start as today.
* **Declared cards** are linted first (:func:`card_lines.lint_card_lines_text`
  — never raises; a malformed declaration is itself a hold reason), then
  every ``Uses: X (write)`` must pass the one-writer test. A ``read`` never
  holds. An ``operator-only`` resource is never claimable by a card at all.
* **Waits across boards** (NESTED 06, design part 3): every
  ``Waits for: <board>/<task>`` ref is resolved through the injected
  boards surface; only a ``done`` target releases the wait. Missing,
  archived, or any other live status holds NAMING it; an unreadable
  target is a named fail-closed reason, never a silent pass.
* **One host-wide lock.** Check-and-claim of a resource is ONE critical
  section under ``<home>/locks/dispatch.lock`` — two boards ticking at the
  same time cannot both see a resource free. ``os.link`` of a fresh temp
  onto the lock path is the acquire (atomic, no create-then-write window);
  the owner pid + an owner liveness test keep a crashed dispatcher from
  stranding the LOCK itself (rename-atomic reclaim: exactly one winner
  unlinks it).
* **No lease to leak.** A worker lease is never trusted as-is: it is
  DERIVED-live — its owner task is re-read from its board (``running`` is
  the only live answer) and the worker process re-tested with Hermes' own
  liveness law (pid + restart-stable fingerprint). Dead, finished, or
  unreadable-past-grace means: reclaim (audit-logged) and start the new
  card. A crashed worker can never strand a lease. The grace window exists
  only for the claim-to-spawn moment (no ``worker_pid`` yet);
  ``MAX_LEASE_AGE`` is the absolute backstop for a board that lies forever.
* **Person holds never go stale.** An ``operator`` lease (``hold``/``release``
  commands) is owned by a person, not a pid — it holds every writer until
  released, for any duration. ``hold`` may not silently evict a RUNNING
  card; that is ``release(force=True)`` then ``hold``: two deliberate acts.
* **Fail direction.** For a DECLARING card every internal fault arrives as
  a reason (never an exception out of :meth:`hook`); a non-declaring card
  has already returned. :class:`HostLockTimeout` holds, it never starts.
* **Read-only boards.** The injected boards surface is read-only by
  construction; this module never opens a board DB for anything but reading
  one task row.
* **Single claim point.** :func:`tree.claim_resource_lock` remains THE claim
  point for anything outside the gate; :class:`Gate` implements that
  ``LockBackend`` protocol, and its ``status()`` truth-tells whether the
  0021 hook is actually registered — "the lock says whether it is real",
  never implied.

Layout — everything under one fixed home per host (``gate_home()`` =
``~/.flightdeck``, never ``HERMES_HOME`` — see its docstring; tests inject
``home=`` or seal ``HOME``), so no default-constructed read/write can graze
a real one::

    <home>/locks/dispatch.lock      host-wide critical section (pid-stamped)
    <home>/locks/leases/<res>.json  the one lease per resource
    <home>/locks/reclaim.log        stale-lease audit trail (append-only)
"""

from __future__ import annotations

import errno
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from . import card_lines as _cl
from .tree import Tree

#: A fresh worker claim has no ``worker_pid`` yet for a moment (claim →
#: spawn). Inside this window an unresolvable owner HOLDS (the race window
#: the lock alone cannot close); past it, it is stale — a crash in that
#: window can never strand the resource either. The same window covers the
#: row's own not-yet-running statuses below: the 0021 hook lets a card
#: through BEFORE hermes flips the row to ``running``, so a second board
#: ticking in between sees exactly ``ready``/``claimed`` + fresh lease.
SPAWN_GRACE = 120.0

#: Statuses a card sits in between the gate's pass and ``running`` (``review``:
#: the dispatcher starts reviewer runs from there, same hook). A fresh
#: lease whose owner row reports one of these is LIVE (in the grace), never
#: stale — this is the two-boards-same-second case (PR 1149 review).
_NOT_YET_RUNNING = ("ready", "claimed", "review")

#: Absolute backstop: a lease this old whose owner STILL claims to be
#: running cannot be trusted forever — a wedged board may not strand a
#: resource beyond this age either. Reclaim is audit-logged.
MAX_LEASE_AGE = 24 * 3600.0

#: How long the gate waits for the host lock before holding the card. The
#: design demands a fast gate; a contested lock is retried on the next tick.
DEFAULT_LOCK_TIMEOUT = 2.0

#: The lease's owner kind: a running CARD (derived-live) or a PERSON
#: (never stale).
WORKER = "worker"
OPERATOR = "operator"

_UNKNOWN_RESOURCE_RE = re.compile(r"unknown resource '([^']+)'")

_HOME_ENV = "HERMES_HOME"   # read by nothing here — named only so greps find the law
_DEFAULT_HOME = "~/.flightdeck"


def gate_home() -> Path:
    """One fixed place per host for locks and leases: ``~/.flightdeck``.

    Deliberately NOT ``HERMES_HOME`` (NESTED 05b hole 3, PR 1149 review):
    three runner shapes exist — the dispatcher (root home exported), an
    orch (``<root>/profiles/<name>`` exported), a person in a shell
    (unset). A home that followed HERMES_HOME would split the lease plane
    across three directories, and a hold written where the dispatcher
    never looks is not a gate. ``~`` is the one anchor all three share
    (same OS user), and ``~/.flightdeck`` is where config/registry/tree
    already live. The daemon's profile→root ladder
    (``project_lifecycle._hermes_root_home``) walks *under* ``profiles/``
    for a different job — writing profile-scoped config; a host-wide lock
    plane simply does not belong to any profile. Tests seal a fake ``HOME``
    or inject ``home=`` explicitly.
    """
    return Path(os.path.expanduser(_DEFAULT_HOME))


class GateError(Exception):
    """Refusal that is a WRONG USE of the gate (unknown resource, empty
    reason, forceless eviction) — distinct from a hold ``reason``, which is
    a normal answer."""


class NoSuchBoardError(GateError):
    """A board FILE that does not exist, from the READ door (NESTED 11b
    point 2). A read must never create what it reads; the typo'd ref is the
    fault, so it arrives NAMED: 'no such board'."""


# --------------------------------------------------------------------------- #
# The host-wide lock file — stale-owner liveness included
# --------------------------------------------------------------------------- #

def _pid_alive(pid: int) -> bool:
    """Existence answer for OUR OWN process class (the lock owner is a
    dispatcher on this host, so a bare liveness test is the law hermes uses
    for its own pid files). Never true for pid <= 0."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True          # exists, someone else's — alive
    except OSError:
        return False
    return True


class HostLock:
    """``<home>/locks/dispatch.lock`` — the ONE host-wide critical section.

    Acquire = write a unique temp, ``os.link`` it onto the lock path
    (atomic: exactly one linker wins). A live owner blocks, within the
    timeout a timeout is the caller's business, and a DEAD owner (or a
    never-linked temp whose writer died) is reclaimed rename-atomically —
    ``os.rename`` onto a unique trash name succeeds for exactly one
    process, and only that winner unlinks. A crashed dispatcher therefore
    can never strand the lock; a racing pair of reclaimers can never
    delete each other's fresh lock.
    """

    def __init__(self, path: Path, *, pid_alive: Callable[[int], bool] = _pid_alive,
                 now: Callable[[], float] = time.time, stale_after: float = 10.0):
        self.path = Path(path)
        self._pid_alive = pid_alive
        self._now = now
        #: an owner that cannot even be read (corrupt json) older than this
        #: is reclaimable; a readable dead pid is reclaimable immediately.
        self._stale_after = stale_after
        self._tmp: Optional[Path] = None

    def acquire(self, timeout: float = DEFAULT_LOCK_TIMEOUT) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"pid": os.getpid(), "label": "hscc-gate",
                              "ts": self._now()})
        # LOOP CLOCK = wall time, always: an injected (test) clock may be
        # frozen, and a retry loop must still terminate on a real budget.
        deadline = time.monotonic() + timeout
        while True:
            tmp = self._write_tmp(payload)
            try:
                os.link(tmp, self.path)
            except FileExistsError:
                os.unlink(tmp)
                if self._reclaim_stale():
                    continue
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.02)
                continue
            except OSError as exc:                   # exotic fs fault
                tmp.unlink(missing_ok=True)
                raise GateError(f"host lock {self.path}: {exc}") from exc
            os.unlink(tmp)                            # ours: linked, done
            self._tmp = None
            return True

    def release(self) -> None:
        """Remove the lock only if it is still OURS (our temp inode linked
        at it). A lock we do not own is left exactly as found — release
        after a reclaim race must never cut another owner's section short."""
        try:
            if self._ours():
                os.unlink(self.path)
        except FileNotFoundError:
            pass

    # -- internals ---------------------------------------------------------- #

    def _write_tmp(self, payload: str) -> Path:
        tmp = self.path.parent / f".{self.path.name}.{os.getpid()}.{os.getpid()*1000+len(payload)%1000:03d}.tmp"
        tmp.write_text(payload, encoding="utf-8")
        return tmp

    def _ours(self) -> bool:
        try:
            return json.loads(self.path.read_text(encoding="utf-8")).get("pid") == os.getpid()
        except (OSError, ValueError):
            return False

    def _reclaim_stale(self) -> bool:
        """True when the incumbent was provably dead (or hopelessly old) and
        WE are the one who removed it."""
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return True                       # already gone: retry at once
        except (OSError, ValueError):
            raw = None
        if isinstance(raw, dict):
            if self._pid_alive(int(raw.get("pid") or -1)):
                return False
        else:
            try:                              # unreadable: age-gate it
                if self._now() - self.path.stat().st_mtime <= self._stale_after:
                    return False
            except FileNotFoundError:
                return True
        trash = self.path.parent / f".{self.path.name}.reclaim.{os.getpid()}"
        try:
            os.rename(self.path, trash)       # exactly ONE reclaimer wins
        except FileNotFoundError:
            return True                       # another won the race: retry
        os.unlink(trash)
        return True


# --------------------------------------------------------------------------- #
# Lease records
# --------------------------------------------------------------------------- #

@dataclass
class Lease:
    resource: str
    type: str                 # worker | operator
    board: str
    task: str
    claimed_at: float
    reason: str = ""

    @classmethod
    def load(cls, path: Path) -> "Lease":
        raw = json.loads(path.read_text(encoding="utf-8"))
        return cls(resource=str(raw["resource"]), type=str(raw["type"]),
                   board=str(raw.get("board", "")), task=str(raw.get("task", "")),
                   claimed_at=float(raw.get("claimed_at", 0.0)),
                   reason=str(raw.get("reason", "")))

    def dump(self) -> str:
        return json.dumps({"resource": self.resource, "type": self.type,
                           "board": self.board, "task": self.task,
                           "claimed_at": self.claimed_at, "reason": self.reason,
                           "writer_pid": os.getpid()}, sort_keys=True)


# --------------------------------------------------------------------------- #
# The default adapters (lazy hermes imports; tests inject fakes)
# --------------------------------------------------------------------------- #

class BoardsAdapter:
    """Reads ONE task row per board through Hermes' own kanban library.

    Imported lazily: importing this module must never require Hermes (the
    same rule as kanban.py). Boards are strictly read-only here.
    """

    def get_running(self, board: str, task_id: str):
        """Read ONE task row, READ-ONLY — never through hermes' connect().

        connect() CREATES and MIGRATES a missing board file, so a typo in a
        ``Waits for: <board>/<task>`` ref used to leave an empty board on
        disk (NESTED 11b point 2). A read opens ``file:...?mode=ro`` (the
        door hscc_daemon.board_pin uses), closes it, and answers a missing
        file with a NAMED :class:`NoSuchBoardError` — the lint per-ref catch
        turns it into a fail-closed hold naming 'no such board'.
        """
        import sqlite3                                           # noqa: PLC0415
        from hermes_cli import kanban_db as _kb                  # noqa: PLC0415
        path = _kb.kanban_db_path(board)
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True,
                                   timeout=1)
        except sqlite3.OperationalError as exc:
            raise NoSuchBoardError(
                f"no such board '{board}' ({path}): {exc}") from exc
        try:
            row = conn.execute(
                "SELECT status, worker_pid, worker_started_at, completed_at "
                "FROM tasks WHERE id = ?", (task_id,)).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return {"status": str(row[0]), "worker_pid": row[1],
                "fingerprint": row[2], "completed_at": row[3]}


def default_worker_alive(pid, started_at) -> bool:
    """Hermes' own worker-liveness law (pid exists AND is not a recycled
    PID since the fingerprint was taken). Lazy import, same interpreter —
    the gate runs INSIDE the (patched) hermes dispatcher."""
    from hermes_cli.kanban_db_dispatch import _worker_alive        # noqa: PLC0415
    return bool(_worker_alive(pid, started_at))


# --------------------------------------------------------------------------- #
# The gate
# --------------------------------------------------------------------------- #

class Gate:
    """The one-writer gate. Constructed once by the plugin registration
    (:func:`hook`), driven per dispatch by the 0021 carrier hook."""

    def __init__(self, *, tree: Optional[Tree] = None,
                 home: Optional[Path] = None,
                 boards=None,
                 worker_alive: Callable[[Optional[int], Optional[str]], bool] = default_worker_alive,
                 pid_alive: Callable[[int], bool] = _pid_alive,
                 now: Callable[[], float] = time.time,
                 spawn_grace: float = SPAWN_GRACE,
                 max_lease_age: float = MAX_LEASE_AGE,
                 host_lock_timeout: float = DEFAULT_LOCK_TIMEOUT,
                 tree_path: Optional[str] = None):
        self._tree = tree
        self._tree_injected = tree is not None
        self._tree_loaded = False
        self._tree_stamp: Optional[tuple] = None
        self._tree_err: Optional[str] = None
        self._tree_path = tree_path
        self.home = Path(home) if home is not None else gate_home()
        self._boards = boards if boards is not None else BoardsAdapter()
        self._worker_alive = worker_alive
        self._pid_alive = pid_alive
        self._now = now
        self._spawn_grace = spawn_grace
        self._max_lease_age = max_lease_age
        self._lock_timeout = host_lock_timeout
        self._gate_module = None   # hermes_cli.kanban_dispatch_gate, wired late
        self._writer_scan = None   # backstop scanner, wired via set_writer_scan

    def set_writer_scan(self, scan) -> None:
        """Wire the backstop scanner: ``running_writers(resource) ->
        iterable[(resource, board, task, line, mode)]`` over RUNNING cards
        that declare the resource. The lease is the race-safe fast path; a
        lease-free scan is what catches a running writer that predates the
        gate (or an older hscc's card). Rows naming the requesting card are
        the card itself and never veto it."""
        self._writer_scan = scan

    # -- surfaces ----------------------------------------------------------- #

    @property
    def tree(self) -> Optional[Tree]:
        return self._resolve_tree()

    @property
    def locks_dir(self) -> Path:
        return self.home / "locks"

    @property
    def leases_dir(self) -> Path:
        return self.locks_dir / "leases"

    def lease_path(self, resource: str) -> Path:
        return self.leases_dir / f"{resource}.json"

    def host_lock(self) -> HostLock:
        return HostLock(self.locks_dir / "dispatch.lock",
                        pid_alive=self._pid_alive, now=self._now)

    def set_gate_module(self, module) -> None:
        """Wire ``hermes_cli.kanban_dispatch_gate`` (the 0021 surface).
        Registration is the plugin's job; this only tells the gate WHERE to
        look so ``status()`` can truth-tell."""
        self._gate_module = module

    def hook(self) -> Callable[[object, Optional[str]], Optional[str]]:
        """The callable the 0021 carrier expects. Never raises: every
        internal fault becomes a reason (fail-CLOSED for declaring cards —
        matching the 0021 boundary, where a raise WOULD also hold, but a
        named reason beats an anonymous error for NESTED 07's readout)."""
        def gate_hook(task, board, dry_run=False):
            try:
                return self.check(task, board, dry_run=dry_run)
            except Exception as exc:                                # noqa: BLE001
                return f"gate error: {type(exc).__name__}: {exc}"
        return gate_hook

    # -- LockBackend (tree.claim_resource_lock's single claim point) --------- #

    def status(self) -> str:
        """``"running"`` only when the 0021 hook surface is present AND a
        gate is actually registered. Not wired = never running = claims
        refused (release law 4, fail-closed)."""
        mod = self._gate_module
        if mod is None:
            return "not_running"
        try:
            return "running" if mod.dispatch_gate_registered() else "not_running"
        except Exception:                                           # noqa: BLE001
            return "not_running"

    def claim(self, resource: str, task: str) -> None:
        """LockBackend entry: claim outside the dispatch flow (an operator
        tool acting FOR a card). Raises ResourceLockError-shaped GateError
        when the resource is not free — tree.claim_resource_lock has
        already enforced the mode/backend law; the one-writer law still
        applies here under the host lock."""
        from .tree import ResourceLockError                         # noqa: PLC0415
        lock = self.host_lock()
        if not lock.acquire(timeout=self._lock_timeout):
            raise ResourceLockError(
                f"resource {resource!r}: host lock busy; claim refused")
        try:
            board, _, task_only = str(task).rpartition("/")
            owner_board = board if task_only else ""
            verdict = self._evaluate(resource, str(task), owner_board)
            if isinstance(verdict, dict):
                raise ResourceLockError(
                    f"resource {resource!r} is already claimed as "
                    f"{verdict}")
            if verdict is not None:
                raise ResourceLockError(verdict)
            self._write_lease(Lease(resource=resource, type=WORKER,
                                    board=owner_board,
                                    task=task_only or str(task),
                                    claimed_at=self._now()))
        finally:
            lock.release()

    # -- the dispatch gate --------------------------------------------------- #

    def check(self, task, board: Optional[str],
              dry_run: bool = False) -> Optional[str]:
        """The veto. Returns a hold reason, or None when the card may start.

        ``dry_run=True`` (0021-extended hook: a ``--dry-run`` dispatch):
        every answer is the one a real tick WOULD give, but NOTHING is
        written — no lease, no reclaim, not even the host lock file. A
        rehearsal must not hold real cards for a worker that never spawns.
        """
        body = getattr(task, "body", None) or ""
        # FAST PATH — before anything else (0021 fail-closed law depends on
        # it): a non-declaring card does NO work at all. The predicate is
        # card_lines.declares_text — a label at line start, VALID or broken,
        # participates (a gate that only caught broken lines would wave a
        # valid `Uses: x (write)` past the one-writer test: the exact
        # collision the design exists to prevent, pinned by
        # test_valid_write_card_is_held_by_another_cards_claim).
        if not _cl.declares_text(body):
            return None
        task_id = str(getattr(task, "id", "") or "")
        board = str(board or "")
        try:
            tree = self._resolve_tree()
            # Board default effort (NESTED 05b hole 5): design allows
            # omitting 'Effort:' when the board belongs to exactly ONE
            # effort. Resolve it here and hand it to lint — 'belongs to'
            # means the board (a registry entry) appears in the effort's
            # `uses`. Two or more efforts: the omission is ambiguous and
            # the reason SAYS SO; naming one Effort: frees the card. Zero:
            # nothing is knowable — lint's 'unknown resource' hold stands.
            default_effort: Optional[str] = None
            parsed = None
            try:
                parsed = _cl.parse_card_lines(body)
            except _cl.MalformedCardLineError:
                pass                       # lint answers malformed lines
            if parsed is not None and parsed.effort is None:
                efforts = self._board_efforts(board)
                if len(efforts) == 1:
                    default_effort = efforts[0]
                elif len(efforts) > 1:
                    return (f"no 'Effort:' line, but board '{board}' belongs "
                            f"to {len(efforts)} efforts "
                            f"({', '.join(efforts)}); name one with 'Effort:'")
            # NESTED 03's lint, verbatim as the reason. NESTED 06 wires the
            # 'Waits for:' resolver: every ref is read through the SAME
            # injected read-only boards surface the lease law uses — the
            # gate's single board seam. lint turns a raising read into a
            # per-ref fail-closed reason; nothing here catches twice.
            reasons = _cl.lint_card_lines_text(
                body, tree=tree, default_effort=default_effort,
                resolve=self._resolve_wait)
            if reasons:
                return "; ".join(reasons)
            declared = [u for u in (parsed.uses if parsed is not None
                                    else _cl.parse_card_lines(body).uses)]
            writes = []
            for u in declared:
                if u.mode != "write":
                    continue                      # a read never holds
                if self._mode_of(u.resource) == "operator-only":
                    return (f"resource '{u.resource}' is operator-only; "
                            "a card may never claim it")
                scan_hold = self._scan_hold(u.resource, task_id)
                if scan_hold is not None:
                    return scan_hold              # a running writer, lease or not
                writes.append(u)
            if not writes:
                return None
            if dry_run:
                # Dry run (0021 extension): decide, write nothing. No host
                # lock even — acquiring ONE IS a filesystem write; a
                # rehearsal has no critical section to protect, and
                # _evaluate(reclaim=False) answers "would take" without
                # deleting anyone's stale lease.
                for u in writes:
                    verdict = self._evaluate(u.resource, task_id, board,
                                             reclaim=False)
                    if isinstance(verdict, dict):
                        continue                # OWN live lease: keeps it
                    if verdict is not None:
                        return verdict          # the hold a real tick gives
                return None
            # ONE critical section for the WHOLE card (NESTED 05b-2): every
            # resource is evaluated under the same lock, and leases are
            # written only if ALL resources came out free. A card that is
            # held keeps NOTHING — two cards, X+Y and Y+X, can therefore
            # never deadlock on half-claims.
            lock = self.host_lock()
            if not lock.acquire(timeout=self._lock_timeout):
                return (f"host lock busy (timeout {self._lock_timeout}s); "
                        "resources not claimed this tick")
            try:
                pending = []
                for u in writes:
                    verdict = self._evaluate(u.resource, task_id, board)
                    if isinstance(verdict, dict):
                        continue                    # OWN live lease: no re-write
                    if verdict is not None:
                        return verdict              # all-or-nothing: nothing written
                    pending.append(Lease(resource=u.resource, type=WORKER,
                                         board=board, task=task_id,
                                         claimed_at=self._now()))
                for lease in pending:
                    self._write_lease(lease)
            finally:
                lock.release()
            return None
        except GateError as exc:
            return f"gate error: {exc}"
        except Exception as exc:                                    # noqa: BLE001
            return f"gate error: {type(exc).__name__}: {exc}"

    def _resolve_wait(self, w):
        """The lint resolver for one ``Waits for:`` ref: the target's
        RECORD, read from the TARGET's own board through the injected
        read-only boards surface — the gate's single board seam, the same
        one the lease law validates against. lint decides on the record
        (status + completed_at, NESTED 11b point 1). A missing row is None
        (lint's 'missing' reason). A raising read is deliberately NOT
        caught here: lint's per-ref guard names it fail-closed, and a
        second catch here would split the fail direction."""
        rec = self._boards.get_running(w.board, w.task)
        if rec is None:
            return None
        return rec

    # -- operator surface: hold / release ------------------------------------ #

    def hold(self, resource: str, reason: str) -> tuple[bool, str]:
        """``hscc project hold X "reason"`` — a PERSON takes the resource.
        Refuses (no write) while a live card holds it: taking a resource
        from a RUNNING card is release(force=True) then hold — two
        deliberate acts, never one accident."""
        reason = (reason or "").strip()
        if not reason:
            raise GateError("a hold needs a reason (it is what every held "
                            "card will quote)")
        self._require_known(resource)
        if self._mode_of(resource) == "operator-only":
            raise GateError(f"resource {resource!r} is operator-only already — "
                            "nothing to hold; a card may never take it either")
        lock = self.host_lock()
        if not lock.acquire(timeout=self._lock_timeout):
            raise GateError(f"host lock busy; hold of {resource!r} refused")
        try:
            lease = self._read_lease(resource)
            if lease is not None and lease.type == WORKER:
                why = self._owner_verdict(resource, lease, task="")
                if why is None:
                    # a LIVE card holds it — two deliberate acts instead:
                    # release(force=True), then hold.
                    return False, (f"resource {resource!r} is being written "
                                   f"by a running card ({lease.board}/"
                                   f"{lease.task}); release it first")
            self._write_lease(Lease(resource=resource, type=OPERATOR,
                                    board="", task="", claimed_at=self._now(),
                                    reason=reason))
            return True, ""
        finally:
            lock.release()

    def release(self, resource: str, *, force: bool = False) -> tuple[bool, str]:
        """``hscc project release X`` — an operator lease always releases;
        a worker lease releases while stale, or with ``force``."""
        self._require_known(resource)
        lock = self.host_lock()
        if not lock.acquire(timeout=self._lock_timeout):
            raise GateError(f"host lock busy; release of {resource!r} refused")
        try:
            path = self.lease_path(resource)
            try:
                lease = Lease.load(path)
            except FileNotFoundError:
                return True, ""                    # already free: idempotent
            if lease.type != OPERATOR:
                why = self._owner_verdict(resource, lease, task="")
                if why is not None and not why.get("no_reclaim"):
                    self._reclaim(resource, lease, why["reason"])
                    return True, ""
                if not force:
                    return False, (
                        f"resource '{resource}' is held by a running card "
                        f"({lease.board}/{lease.task}) or cannot be proven "
                        "otherwise; release with force to evict it")
            os.unlink(path)
            return True, ""
        finally:
            lock.release()

    # -- internals ----------------------------------------------------------- #

    def _board_efforts(self, board: str) -> list[str]:
        """Efforts the board belongs to: effort nodes whose ``uses`` name it.

        Design law: a card may omit ``Effort:`` when this list has exactly
        one entry (the caller applies it as lint's ``default_effort``).
        """
        tree = self._resolve_tree()
        if tree is None or not board:
            return []
        return [n.name for n in tree.nodes
                if n.kind == "effort" and board in (n.uses or [])]

    def _scan_hold(self, resource: str, task_id: str) -> Optional[str]:
        """Backstop leg: a RUNNING card declaring this resource for write
        holds, lease or no lease. Never vetoes the requester's own row."""
        if self._writer_scan is None:
            return None
        try:
            rows = list(self._writer_scan.running_writers(resource))
        except Exception as exc:                    # noqa: BLE001
            # fail-CLOSED for a declaring card: an unanswerable scan is a
            # held card naming the fault, never a start.
            return (f"gate error: writer scan for '{resource}' failed: "
                    f"{type(exc).__name__}: {exc}")
        for row in rows:
            _res, r_board, r_task, _line, r_mode = row
            if r_mode != "write" or r_task == task_id:
                continue                            # reads pass; self passes
            return (f"resource '{resource}' is being written by running card "
                    f"{r_board}/{r_task} (no gate lease on record)")
        return None

    def _resolve_tree(self) -> Optional[Tree]:
        """The tree, re-read when the FILE changed (NESTED 05b hole 4).

        An injected tree (tests, embedders) is the caller's object and is
        returned untouched. A path-resolved tree is cached only as long as
        the file's (mtime_ns, size) stamp matches — a resource added to
        tree.yaml is known on the NEXT tick, not after a gateway restart.
        A file broken after the change holds DECLARING cards with that
        named reason (fail-closed; the 0021 fast path keeps non-declaring
        cards free, they never reach here), and retries on the next change.
        """
        if self._tree_injected:
            return self._tree
        from .tree import TreeError, load_tree, resolve_tree_path   # noqa: PLC0415
        path = resolve_tree_path(self._tree_path)
        try:
            st = path.stat()
            stamp: Optional[tuple] = (st.st_mtime_ns, st.st_size)
        except OSError:
            stamp = None                    # missing (or unreadable) = no tree
        if not self._tree_loaded or stamp != self._tree_stamp:
            self._tree_loaded = True
            self._tree_stamp = stamp
            self._tree_err = None
            self._tree = None
            if stamp is not None:
                try:
                    self._tree = load_tree(path=str(path))
                except TreeError as exc:
                    self._tree_err = f"tree file {path} is broken: {exc}"
        if self._tree_err is not None:
            raise GateError(self._tree_err)
        return self._tree

    def _require_known(self, resource: str) -> None:
        tree = self._resolve_tree()
        if tree is None or self._mode_of(resource) is None:
            raise GateError(f"resource {resource!r} is not defined on the tree")

    def _mode_of(self, resource: str) -> Optional[str]:
        tree = self._resolve_tree()
        if tree is None:
            return None
        for node in tree.nodes:
            for res in node.resources:
                if res.name == resource:
                    return res.mode
        return None

    def _read_lease(self, resource: str) -> Optional[Lease]:
        try:
            return Lease.load(self.lease_path(resource))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError) as exc:
            raise GateError(f"lease file for {resource!r} is unreadable: {exc}")

    def _is_mine(self, resource: str, task_id: str) -> bool:
        lease = self._read_lease(resource)
        return bool(lease is not None and lease.type == WORKER
                    and lease.task == task_id)

    def _is_operator(self, resource: str) -> bool:
        lease = self._read_lease(resource)
        return bool(lease is not None and lease.type == OPERATOR)

    def _owner_verdict(self, resource: str, lease: Lease, *, task: str):
        """None = the owner still HOLDS (the caller must refuse);
        a dict = the lease is STALE for reason ``["reason"]`` (str)."""
        age = self._now() - lease.claimed_at
        if lease.type == OPERATOR:
            return None                             # persons do not crash
        if age > self._max_lease_age:
            return {"reason": f"claimed {int(age)}s ago (past the "
                              f"{int(self._max_lease_age)}s backstop)"}
        try:
            rec = self._boards.get_running(lease.board, lease.task)
        except Exception as exc:                    # noqa: BLE001
            # A board that RAISES is a determinate fault, not a race (a
            # not-yet-visible row comes back as None, not an error): hold
            # the waiting card at once — fail-closed — but RECLAIM never:
            # an unreachable board is not evidence that a worker died.
            # Only the max-age backstop ends that.
            if age > self._max_lease_age:
                return {"reason": f"owner unreadable past the backstop: {exc}"}
            return {"reason": (f"owner on board {lease.board!r} cannot be "
                               f"verified (holding, not starting): {exc}"),
                    "no_reclaim": True}
        if rec is None:
            if age <= self._spawn_grace:
                return None                         # row not visible yet
            return {"reason": "owner card is gone (missing board row)"}
        if rec.get("status") != "running":
            status = rec.get("status")
            # A card sits in 'ready'/'claimed' for the SAME claim-to-spawn
            # window the pid-less grace covers (the 0021 hook runs BEFORE
            # hermes sets the row to running — a second board ticking in
            # between must not call the fresh lease stale and start a
            # second writer). Other non-running statuses are determinate:
            # stale at once.
            if status in _NOT_YET_RUNNING and age <= self._spawn_grace:
                return None
            return {"reason": f"owner card is {status!r}, not running"}
        pid, fp = rec.get("worker_pid"), rec.get("fingerprint")
        if pid is None:
            if age <= self._spawn_grace:
                return None                         # claim-to-spawn window
            return {"reason": "no worker was ever spawned for the owner "
                              "past the grace"}
        if not self._worker_alive(pid, fp):
            return {"reason": f"worker pid {pid} is not alive as the "
                              "fingerprinted process"}
        return None

    def _evaluate(self, resource: str, task_id: str, board: str, *,
                  reclaim: bool = True):
        """Under the host lock: the hold reason for THIS card, or None when
        it may take (or keep) the resource. A stale lease of ANY owner is
        reclaimed here — the reclaim IS the release of a dead worker.

        ``reclaim=False`` (dry run): a stale lease answers None ("would
        take") but is LEFT on disk — a rehearsal deletes nothing.
        """
        lease = self._read_lease(resource)
        if lease is None:
            return None                              # free
        if lease.type == OPERATOR:
            return (f"resource '{resource}' is held by the operator "
                    f"(since {_fmt(lease.claimed_at)}): {lease.reason}")
        verdict = self._owner_verdict(resource, lease, task=task_id)
        if verdict is not None and not verdict.get("no_reclaim"):
            if not reclaim:
                return None                          # would take; write nothing
            self._reclaim(resource, lease, verdict["reason"])
            return None                              # stale: retake it here
        if verdict is not None:
            return f"resource '{resource}': {verdict['reason']}"
        qualified = f"{board}/{task_id}"
        if lease.board == board and (lease.task == task_id
                                     or lease.task == qualified.rsplit("/", 1)[-1]):
            # our own live lease: the caller must NOT re-write it (a fresh
            # claimed_at on every re-tick would let a zombie pair
            # ping-pong the resource past every staleness law)
            return {"owned": True}
        return (f"resource '{resource}' is written by "
                f"{lease.board}/{lease.task} since "
                f"{_fmt(lease.claimed_at)}")

    def _write_lease(self, lease: Lease) -> None:
        self.leases_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.lease_path(lease.resource).with_suffix(".json.tmp")
        tmp.write_text(lease.dump(), encoding="utf-8")
        os.replace(tmp, self.lease_path(lease.resource))

    def _reclaim(self, resource: str, lease: Lease, why: str) -> None:
        """Delete a stale lease rename-atomically (exactly one reclaimer)
        and audit it — 'no lease to leak' must be observable."""
        trash = self.lease_path(resource).with_name(f"{resource}.stale")
        try:
            os.rename(self.lease_path(resource), trash)
        except FileNotFoundError:
            return                                   # another tick beat us
        try:
            os.unlink(trash)
        except OSError:
            pass
        self.locks_dir.mkdir(parents=True, exist_ok=True)
        line = (f"{_fmt(self._now())} reclaimed '{resource}' "
                f"({lease.board}/{lease.task}) — {why}\n")
        with (self.locks_dir / "reclaim.log").open("a", encoding="utf-8") as fh:
            fh.write(line)


def _fmt(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
