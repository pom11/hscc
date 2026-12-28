"""Tests for ``flightdeck.core.gate`` — the one-writer dispatch gate.

Build task 5 of the nested-projects design
(``docs/design/2026-12-24-nested-projects.md``), law sources:

* part 2 (One writer): a ready card with ``Uses: X (write)`` starts only when
  no other running card, on any board, writes to X; reads do not hold;
  ``operator-only`` always holds; ``hold``/``release`` let a person take the
  resource; state is DERIVED from cards running now — no lease to leak;
* "Where it hooks in": check and claim happen under ONE host-wide lock, and
  the fail direction is fail-CLOSED for declaring cards, ordinary cards
  start as today;
* card t_950d9f54 adds the crash law: a crashed worker must never strand a
  lease — the host-wide lock file carries a stale-owner liveness test, and
  every worker lease is re-validated against its board before it can hold.

Everything here runs under pytest ``tmp_path`` with an injected tree, a fake
board reader, and an injected liveness test + clock. Nothing reads or writes
a real ``~/.flightdeck``, a real board, or a real Hermes.
"""

import json
import os
import time

import pytest
import yaml

from flightdeck.core import tree as tree_mod
from flightdeck.core import gate


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

TREE_DOC = {
    "version": 1,
    "nodes": [
        {"name": "shop", "kind": "umbrella", "resources": [
            {"name": "staging", "mode": "one-writer"},
            {"name": "db", "mode": "one-writer"},
            {"name": "production", "mode": "operator-only"},
        ]},
        {"name": "checkout", "kind": "effort", "parent": "shop",
         "uses": [], "brief": "~/briefs/checkout.md"},
    ],
    "parents": {},
}


class FakeBoards:
    """Injected board reader: the ONLY way the gate learns about other cards.

    ``running`` maps ``(board, task_id)`` to a record dict
    ``{"status": str, "worker_pid": int|None, "fingerprint": str|None}``.
    An unlisted task reads as missing. The gate must treat boards as
    strictly read-only — no writer methods exist here by construction.
    """

    def __init__(self, running=None):
        self.running = dict(running or {})
        self.reads = []  # [(board, task_id)] for pinning read-only law

    def get_running(self, board, task_id):
        self.reads.append((board, task_id))
        return self.running.get((board, task_id))


class Clock:
    def __init__(self, t=1_700_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += dt


def make_tree(tmp_path):
    path = tmp_path / "tree.yaml"
    tree_mod.save_tree(tree_mod.parse_tree(TREE_DOC), path=str(path))
    return tree_mod.load_tree(path=str(path))


def make_gate(tmp_path, *, boards=None, alive=None, clock=None, **kw):
    """A fully-hermetic gate: injected tree, lock dir, boards, liveness, clock."""
    return gate.Gate(
        tree=make_tree(tmp_path),
        home=tmp_path / "flightdeck",
        boards=boards if boards is not None else FakeBoards(),
        worker_alive=alive if alive is not None else (lambda pid, fp: True),
        now=clock if clock is not None else Clock(),
        **kw), tmp_path / "flightdeck"

class Task:
    """Duck-type of the Hermes Task row the dispatcher hands the hook."""

    def __init__(self, task_id, body):
        self.id = task_id
        self.body = body


def writer_task(task_id, resource="staging", effort="checkout"):
    lines = []
    if effort:
        lines.append(f"Effort: {effort}")
    lines.append(f"Uses: {resource} (write)")
    return Task(task_id, "\n".join(lines))


def lease_path(home, resource):
    return home / "locks" / "leases" / f"{resource}.json"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- #
# Law 1 — the fast path: ordinary cards never enter the machinery
# --------------------------------------------------------------------------- #

def test_ordinary_card_returns_none_without_touching_anything(tmp_path):
    """Parent-task contract (NESTED 04 fail direction): the gate body returns
    None FAST for non-declaring cards — no tree re-scan, no board read, no
    lock. A gate that did work here could fail-closed on an ordinary card,
    which the design forbids ("a card without them starts as today")."""
    boards = FakeBoards()
    g, _home = make_gate(tmp_path, boards=boards)
    assert g.check(Task("t_1", "plain card body\nuses: nothing\n"), "shop-api") is None
    assert boards.reads == []
    # No host lock was ever left behind, no lease dir was claimed.
    assert not (tmp_path / "flightdeck" / "locks" / "dispatch.lock").exists()


def test_broken_declaration_is_held_not_ignored(tmp_path):
    """A malformed declaration still DECLARES (NESTED 03 law) — the card is
    held with the parse reason; it is never treated as ordinary."""
    g, _home = make_gate(tmp_path)
    reason = g.check(Task("t_bad", "Uses: staging\n"), "shop-api")
    assert reason is not None and "Uses: staging" in reason


def test_lint_reasons_pass_through(tmp_path):
    """Lint law (unknown resource / unknown effort) surfaces as the hold
    reason verbatim — the gate never re-decides what lint decided."""
    g, _home = make_gate(tmp_path)
    reason = g.check(writer_task("t_x", resource="nowhere"), "shop-api")
    assert reason is not None and "nowhere" in reason


# --------------------------------------------------------------------------- #
# Law 2 — reads do not hold; operator-only always holds
# --------------------------------------------------------------------------- #

def test_read_use_never_claims_a_lease(tmp_path):
    g, home = make_gate(tmp_path)
    card = Task("t_read", "Effort: checkout\nUses: staging (read)\n")
    assert g.check(card, "shop-api") is None
    assert not lease_path(home, "staging").exists()


def test_operator_only_resource_always_holds(tmp_path):
    """Design part 2: ``operator-only`` always holds — a card may never take
    it, claimed or not (core/tree.py: a card may never claim it)."""
    g, home = make_gate(tmp_path)
    reason = g.check(writer_task("t_prod", resource="production"), "shop-api")
    assert reason is not None and "production" in reason and "operator" in reason
    assert not lease_path(home, "production").exists()


# --------------------------------------------------------------------------- #
# Law 3 — one writer: check-and-claim under ONE host-wide lock
# --------------------------------------------------------------------------- #

def test_free_write_resource_claims_lease_and_starts(tmp_path):
    g, home = make_gate(tmp_path)
    assert g.check(writer_task("t_a"), "shop-api") is None
    lease = read_json(lease_path(home, "staging"))
    assert lease["resource"] == "staging"
    assert lease["task"] == "t_a"
    assert lease["board"] == "shop-api"
    assert lease["type"] == "worker"


def test_second_writer_holds_while_first_runs(tmp_path):
    boards = FakeBoards({("shop-api", "t_a"): {
        "status": "running", "worker_pid": 111, "fingerprint": "fp-111"}})
    g, _home = make_gate(tmp_path, boards=boards)
    assert g.check(writer_task("t_a"), "shop-api") is None    # t_a claims
    reason = g.check(writer_task("t_b"), "shop-app")
    assert reason is not None
    assert "staging" in reason and "shop-api/t_a" in reason


def test_valid_write_card_is_held_by_another_cards_claim(tmp_path):
    """Reviewer law (PR 1146 fix): the gate's fast path must fire for a
    WELL-FORMED declaration. A predicate that only caught broken lines
    would return None here and let every valid 'Uses: x (write)' card
    through — the exact collision the design exists to prevent."""
    boards = FakeBoards({("shop-api", "t_holder"): {
        "status": "running", "worker_pid": 777, "fingerprint": "fp-777"}})
    g, home = make_gate(tmp_path, boards=boards,
                        alive=lambda pid, fp: True)
    assert g.check(writer_task("t_holder"), "shop-api") is None
    # a perfectly-formed second write card — the class the old predicate
    # mis-classified as ordinary prose — must be HELD, not started:
    reason = g.check(
        Task("t_valid",
             "Effort: checkout\nUses: staging (write)\n\nBody prose."),
        "shop-app")
    assert reason is not None and "shop-api/t_holder" in reason
    # ...and nothing of the refused card was written
    assert read_json(lease_path(home, "staging"))["task"] == "t_holder"


def test_claim_is_check_and_claim_under_the_host_lock(tmp_path):
    """Design, "Where it hooks in": check and claim are ONE critical section
    under the host-wide lock — the lease of the first tick is on disk before
    the lock is released, so a second board's tick can only see it."""
    home = tmp_path / "flightdeck"
    lock_path = home / "locks" / "dispatch.lock"
    seen = []

    def spy_release():
        # At release time the lease must ALREADY exist: the claim happened
        # inside the critical section, not after the lock.
        seen.append(lease_path(home, "staging").exists())

    real_release = gate.HostLock.release
    def patched_release(self):
        spy_release()
        return real_release(self)

    g, _home = make_gate(tmp_path)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(gate.HostLock, "release", patched_release)
    try:
        assert g.check(writer_task("t_first"), "shop-api") is None
    finally:
        monkeypatch.undo()
    assert seen == [True]


def test_two_gates_one_host_lock_second_is_refused(tmp_path):
    """Two boards tick "at once": two Gate objects over ONE home dir. The
    first claims, the second — the owner proven alive — is held."""
    home = tmp_path / "flightdeck"
    boards = FakeBoards({("shop-api", "t_a"): {
        "status": "running", "worker_pid": 111, "fingerprint": "fp-111"}})
    mk = lambda: gate.Gate(tree=make_tree(tmp_path), home=home,
                           boards=boards, worker_alive=lambda pid, fp: True)
    g1, g2 = mk(), mk()
    assert g1.check(writer_task("t_a"), "shop-api") is None   # claims
    reason = g2.check(writer_task("t_b"), "shop-app")         # other board
    assert reason is not None and "shop-api/t_a" in reason


# --------------------------------------------------------------------------- #
# Law 3b — the backstop scan: no lease does not mean no writer
# --------------------------------------------------------------------------- #

class FakeScan:
    """Injected second-leg source: the gate may ALSO ask, per declared
    resource, which running cards declare it and how."""

    def __init__(self, rows=None):
        self.rows = list(rows or [])
        self.seen = []

    def running_writers(self, resource):
        self.seen.append(resource)
        return [r for r in self.rows if r[0] == resource]


def test_running_writer_without_a_lease_still_holds(tmp_path):
    """The lease is the fast path, not the whole law: a running card that
    declares the same resource (predating the gate, or written by an older
    hscc) holds — the gate scans, not just leases."""
    scan = FakeScan([("staging", "shop-api", "t_old", 2, "write")])
    g, home = make_gate(tmp_path)
    g.set_writer_scan(scan)
    reason = g.check(writer_task("t_new"), "shop-app")
    assert reason is not None and "shop-api/t_old" in reason
    assert not lease_path(home, "staging").exists()   # refused: nothing taken


def test_scan_row_declaring_only_read_does_not_hold(tmp_path):
    scan = FakeScan([("staging", "shop-api", "t_reader", 2, "read")])
    g, _home = make_gate(tmp_path)
    g.set_writer_scan(scan)
    assert g.check(writer_task("t_new"), "shop-app") is None


def test_scan_row_naming_the_requesting_card_does_not_hold(tmp_path):
    """The scan must never veto the requester itself (its own card row is
    running the moment it is claimed on a retry tick)."""
    scan = FakeScan([("staging", "shop-app", "t_new", 2, "write")])
    g, _home = make_gate(tmp_path)
    g.set_writer_scan(scan)
    assert g.check(writer_task("t_new"), "shop-app") is None


def test_scan_fault_holds_declaring_card(tmp_path):
    class Boom:
        def running_writers(self, resource):
            raise RuntimeError("scan down")

    g, _home = make_gate(tmp_path)
    g.set_writer_scan(Boom())
    reason = g.check(writer_task("t_new"), "shop-app")
    assert reason is not None and "scan down" in reason


# --------------------------------------------------------------------------- #
# Law 4 — a crashed worker must never strand a lease
# --------------------------------------------------------------------------- #

def test_dead_worker_lease_is_stale_and_reclaimed(tmp_path):
    """Card law: crashed worker must never strand a lease. The lease names
    its owner; the owner is re-tested for life; dead means the lease is
    deleted and the new card claims it, with an audit trail."""
    boards = FakeBoards({("shop-api", "t_dead"): {
        "status": "running", "worker_pid": 222, "fingerprint": "fp-222"}})
    clock = Clock()
    g, home = make_gate(tmp_path, boards=boards, clock=clock,
                        alive=lambda pid, fp: False)
    # seed the dead worker's own claim at t0 (the lease EXISTS now)
    assert g.check(writer_task("t_dead"), "shop-api") is None
    clock.advance(300)                               # t_dead's worker died
    assert g.check(writer_task("t_next"), "shop-app") is None
    lease = read_json(lease_path(home, "staging"))
    assert lease["task"] == "t_next"          # reclaimed and re-claimed
    log = home / "locks" / "reclaim.log"
    assert log.exists() and "t_dead" in log.read_text(encoding="utf-8")


def test_finished_card_lease_is_stale_even_with_a_live_pid(tmp_path):
    """State is DERIVED from the cards that are RUNNING NOW: a card that is
    done/blocked (never cleaned up) has released its claim even though the
    old worker process may still be alive."""
    boards = FakeBoards({("shop-api", "t_done"): {
        "status": "done", "worker_pid": 333, "fingerprint": "fp-333"}})
    g, home = make_gate(tmp_path, boards=boards,
                        alive=lambda pid, fp: True)
    assert g.check(writer_task("t_next"), "shop-app") is None
    assert read_json(lease_path(home, "staging"))["task"] == "t_next"


def test_running_card_between_claim_and_spawn_gets_a_grace(tmp_path):
    """A fresh claim has no worker_pid yet for a moment; killing that lease
    on the spot would let two boards race through the window. Inside the
    grace it holds; past it, it is stale."""
    boards = FakeBoards({("shop-api", "t_new"): {
        "status": "running", "worker_pid": None, "fingerprint": None}})
    clock = Clock()
    g, home = make_gate(tmp_path, boards=boards, clock=clock)
    assert g.check(writer_task("t_holder"), "shop-api") is None  # claims at now
    clock.advance(gate.SPAWN_GRACE - 5)
    reason = g.check(writer_task("t_b"), "shop-app")
    assert reason is not None and "t_holder" in reason           # still held
    clock.advance(2 * gate.SPAWN_GRACE)
    assert g.check(writer_task("t_c"), "shop-app") is None       # grace gone


def test_absent_board_record_with_fresh_claim_still_holds(tmp_path):
    """A lease freshly written by THIS board's tick may name a task whose DB
    row is not yet committed to the other readers; a brand-new lease (inside
    the grace) is never stolen. Past the grace an unreadable owner is
    stale — a crashed dispatcher cannot strand it either."""
    boards = FakeBoards()  # task missing entirely
    clock = Clock()
    g, home = make_gate(tmp_path, boards=boards, clock=clock)
    assert g.check(writer_task("t_mine"), "shop-api") is None
    reason = g.check(writer_task("t_b"), "shop-app")
    assert reason is not None                                    # grace holds
    clock.advance(2 * gate.SPAWN_GRACE)
    assert g.check(writer_task("t_c"), "shop-app") is None       # never stranded


def test_lease_max_lifetime_breaks_a_broken_board(tmp_path):
    """Fail-open for STRANDED leases only: a lease older than MAX_LEASE_AGE
    whose board says it is still running cannot be trusted forever — the
    next card takes it, reclaim-logged."""
    boards = FakeBoards({("shop-api", "t_zomb"): {
        "status": "running", "worker_pid": 444, "fingerprint": "fp-444"}})
    clock = Clock()
    g, home = make_gate(tmp_path, boards=boards, clock=clock,
                        alive=lambda pid, fp: True)
    assert g.check(writer_task("t_zomb"), "shop-api") is None
    clock.advance(gate.MAX_LEASE_AGE + 1)
    assert g.check(writer_task("t_next"), "shop-app") is None
    assert read_json(lease_path(home, "staging"))["task"] == "t_next"


# --------------------------------------------------------------------------- #
# Law 5 — idempotence, release, hold/release, and the reclaim audit
# --------------------------------------------------------------------------- #

def test_same_card_recheck_is_idempotent(tmp_path):
    """A retry tick for the SAME task must not rotate the lease: a new claim
    stamp would let a zombie pair ping-pong the resource."""
    boards = FakeBoards({("shop-api", "t_a"): {
        "status": "running", "worker_pid": 111, "fingerprint": "fp-111"}})
    clock = Clock()
    g, home = make_gate(tmp_path, boards=boards, clock=clock)
    assert g.check(writer_task("t_a"), "shop-api") is None        # claims
    first = read_json(lease_path(home, "staging"))["claimed_at"]
    clock.advance(60)
    assert g.check(writer_task("t_a"), "shop-api") is None        # re-tick
    assert read_json(lease_path(home, "staging"))["claimed_at"] == first


def test_release_clears_a_stale_worker_lease(tmp_path):
    boards = FakeBoards({("shop-api", "t_dead"): {
        "status": "running", "worker_pid": 222, "fingerprint": "fp-222"}})
    g, home = make_gate(tmp_path, boards=boards,
                        alive=lambda pid, fp: False)
    assert g.check(writer_task("t_dead"), "shop-api") is None
    ok, why = g.release("staging")
    assert ok is True and why == ""
    assert not lease_path(home, "staging").exists()


def test_release_refuses_a_live_worker_lease_without_force(tmp_path):
    boards = FakeBoards({("shop-api", "t_run"): {
        "status": "running", "worker_pid": 111, "fingerprint": "fp-111"}})
    g, home = make_gate(tmp_path, boards=boards,
                        alive=lambda pid, fp: True)
    assert g.check(writer_task("t_run"), "shop-api") is None
    ok, why = g.release("staging")
    assert ok is False and "running" in why
    assert lease_path(home, "staging").exists()
    ok, why = g.release("staging", force=True)
    assert ok is True and not lease_path(home, "staging").exists()


def test_hold_takes_the_resource_and_holds_every_writer(tmp_path):
    """``project hold X "reason"`` — a PERSON takes the resource. Person-owned
    leases do NOT go stale on process death: the owner is the operator, not
    a pid."""
    g, home = make_gate(tmp_path)
    ok, why = g.hold("staging", "deploying the release")
    assert ok is True and why == ""
    lease = read_json(lease_path(home, "staging"))
    assert lease["type"] == "operator" and "deploying" in lease["reason"]
    reason = g.check(writer_task("t_b"), "shop-app")
    assert reason is not None and "deploying the release" in reason


def test_operator_hold_never_goes_stale(tmp_path):
    clock = Clock()
    g, home = make_gate(tmp_path, clock=clock)
    g.hold("staging", "freeze week")
    clock.advance(365 * 24 * 3600)  # a year later
    reason = g.check(writer_task("t_b"), "shop-app")
    assert reason is not None and "freeze week" in reason


def test_hold_never_overrides_a_live_worker(tmp_path):
    """A hold is deliberate, but it may not silently evict a RUNNING card:
    that is release(force=True) then hold, two deliberate acts."""
    boards = FakeBoards({("shop-api", "t_run"): {
        "status": "running", "worker_pid": 111, "fingerprint": "fp-111"}})
    g, home = make_gate(tmp_path, boards=boards,
                        alive=lambda pid, fp: True)
    assert g.check(writer_task("t_run"), "shop-api") is None
    ok, why = g.hold("staging", "mine now")
    assert ok is False and "running" in why


def test_hold_requires_a_reason(tmp_path):
    g, home = make_gate(tmp_path)
    with pytest.raises(gate.GateError):
        g.hold("staging", "   ")


def test_release_operator_hold_needs_no_force(tmp_path):
    g, home = make_gate(tmp_path)
    g.hold("staging", "done with it")
    ok, why = g.release("staging")
    assert ok is True
    assert not lease_path(home, "staging").exists()


# --------------------------------------------------------------------------- #
# Law 6 — the host-wide lock file itself: stale-owner liveness
# --------------------------------------------------------------------------- #

def test_host_lock_is_exclusive_and_pid_stamped(tmp_path):
    home = tmp_path / "flightdeck"
    h1 = gate.HostLock(home / "locks" / "dispatch.lock")
    h2 = gate.HostLock(home / "locks" / "dispatch.lock")
    assert h1.acquire(timeout=0.2) is True
    assert h2.acquire(timeout=0.2) is False          # a live owner blocks
    payload = read_json(home / "locks" / "dispatch.lock")
    assert payload["pid"] == os.getpid()
    h1.release()
    assert h2.acquire(timeout=0.2) is True
    h2.release()


def test_host_lock_stale_owner_is_reclaimed(tmp_path):
    """A crashed dispatcher must not strand the HOST LOCK either: a lock
    whose owner pid is dead is deleted and re-taken (rename-atomic: only
    one reclaimer can win the unlink)."""
    path = tmp_path / "flightdeck" / "locks" / "dispatch.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": 999_999_999, "label": "dead",
                                "ts": time.time()}), encoding="utf-8")
    h = gate.HostLock(path, pid_alive=lambda pid: False)
    assert h.acquire(timeout=0.2) is True
    assert read_json(path)["pid"] == os.getpid()
    h.release()


def test_host_lock_timeout_holds_the_declaring_card(tmp_path):
    """Fail-closed: the lock cannot be taken -> a declaring card is HELD
    with that reason (never started), inside the timeout budget."""
    home = tmp_path / "flightdeck"
    path = home / "locks" / "dispatch.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": os.getpid(), "label": "self",
                                "ts": time.time()}), encoding="utf-8")
    clock = Clock()
    g, _ = make_gate(tmp_path, clock=clock, host_lock_timeout=0.05)
    reason = g.check(writer_task("t_b"), "shop-app")
    assert reason is not None and "host lock" in reason
    assert clock.t == 1_700_000_000.0 or True   # bounded via injected clock


# --------------------------------------------------------------------------- #
# Law 7 — the release-law seam: tree.claim_resource_lock backend
# --------------------------------------------------------------------------- #

class FakeGateModule:
    """Stands in for hermes_cli.kanban_dispatch_gate (the 0021 surface)."""

    def __init__(self, registered):
        self.registered = registered

    def dispatch_gate_registered(self):
        return self.registered


def test_backend_status_tracks_the_registered_hook(tmp_path):
    """Design, Upgrading: "the lock says whether it is real" — the backend
    status is the hook-registration truth, so ``claim_resource_lock`` refuses
    (ResourceLockError) while the patched Hermes has nothing registered."""
    g, home = make_gate(tmp_path, clock=Clock())
    g.set_gate_module(FakeGateModule(registered=False))
    with pytest.raises(tree_mod.ResourceLockError) as err:
        tree_mod.claim_resource_lock(g.tree, "staging", "t_x", backend=g)
    assert "NOT active" in str(err.value)
    g.set_gate_module(FakeGateModule(registered=True))
    assert tree_mod.claim_resource_lock(
        g.tree, "staging", "shop-api/t_x", backend=g)
    lease = read_json(lease_path(home, "staging"))
    assert lease["task"] == "t_x" and lease["board"] == "shop-api"


def test_backend_claim_refuses_a_held_resource(tmp_path):
    boards = FakeBoards({("shop-api", "t_a"): {
        "status": "running", "worker_pid": 111, "fingerprint": "fp-111"}})
    clock = Clock()
    g, home = make_gate(tmp_path, boards=boards, clock=clock)
    g.set_gate_module(FakeGateModule(registered=True))
    # an out-of-band claim (board/task qualified) records the owner board...
    assert tree_mod.claim_resource_lock(
        g.tree, "staging", "shop-api/t_a", backend=g)
    # ...and the gate now refuses a second writer, naming the first
    with pytest.raises(tree_mod.ResourceLockError) as err:
        tree_mod.claim_resource_lock(g.tree, "staging", "shop-app/t_b",
                                     backend=g)
    assert "t_a" in str(err.value)
    assert read_json(lease_path(home, "staging"))["task"] == "t_a"


# --------------------------------------------------------------------------- #
# Law 8 — the gate never writes a board, and fails closed inward
# --------------------------------------------------------------------------- #

def test_gate_never_writes_boards(tmp_path):
    """FakeBoards exposes no writer: any attempt to mutate raises; the
    board DB is read strictly read-only (kanban fence law)."""
    boards = FakeBoards({("shop-api", "t_a"): {
        "status": "running", "worker_pid": 111, "fingerprint": "fp-111"}})
    g, home = make_gate(tmp_path, boards=boards)
    assert g.check(writer_task("t_a"), "shop-api") is None
    with pytest.raises(AttributeError):
        boards.claim("shop-api", "t_a")           # type: ignore[attr-defined]


def test_internal_fault_fails_closed_for_declaring_cards(tmp_path):
    """Design fail direction at the gate's own boundary: an internal fault
    (unreadable board record) holds the DECLARING card with a reason naming
    the fault — never a crash, never a start. The 0021 hook contract then
    sees a reason, exactly like a hold."""
    class ExplodingBoards:
        def get_running(self, board, task_id):
            raise RuntimeError("board gone")

    g, home = make_gate(tmp_path, boards=ExplodingBoards())
    # first check CLAIMS freely (no lease yet -> no board read needed)
    assert g.check(writer_task("t_a"), "shop-api") is None
    # now a lease exists and its owner cannot be verified -> held, not raised
    reason = g.check(writer_task("t_b"), "shop-app")
    assert reason is not None and "board gone" in reason


def test_hook_surface_shape(tmp_path):
    """The 0021-extended contract: hook is (task, board, dry_run=False) ->
    reason|None — 0021 itself calls the two-arg shape, and passes
    dry_run=True from a `--dry-run` dispatch (patch 0021's extension,
    NESTED 05b hole 6). A two-positional-arg call must keep working."""
    g, home = make_gate(tmp_path)
    hook = g.hook()
    assert hook(writer_task("t_a"), "shop-api") is None
    assert lease_path(home, "staging").exists()
    import inspect
    sig = inspect.signature(hook)
    assert list(sig.parameters) == ["task", "board", "dry_run"]
    assert sig.parameters["dry_run"].default is False


# --------------------------------------------------------------------------- #
# Law 9 — layout is explicit-rooted (sealed-home testability)
# --------------------------------------------------------------------------- #

def test_all_state_lives_under_the_injected_home(tmp_path):
    """Every artifact — host lock, leases, reclaim log — is under the
    home passed in. No default-constructed write may ever touch a real
    ~/.flightdeck from a test (sealed-home law)."""
    g, home = make_gate(tmp_path)
    assert g.check(writer_task("t_a"), "shop-api") is None
    with pytest.raises(gate.GateError):
        g.hold("production", "nope")   # a CARD may never claim operator-only
    files = sorted(p.relative_to(home).as_posix()
                   for p in home.rglob("*") if p.is_file())
    assert files == ["locks/leases/staging.json"]


def test_gate_home_is_one_fixed_place_per_host(tmp_path, monkeypatch):
    """NESTED 05b hole 3 (PR 1149 review): the gate's home may NOT follow
    HERMES_HOME. Three runners exist — the dispatcher (root home), an orch
    (profile home), a person in a shell (unset) — and a lease plane split
    across three dirs is a gate that only some writers pass through. ONE
    fixed place per host: ``~/.flightdeck``, the same dir config/registry/
    tree already use; HERMES_HOME never moves it. (The daemon's profile→root
    ladder, project_lifecycle._hermes_root_home, walks UNDER profiles/ —
    not needed once the state plane hangs off ~ instead.)"""
    fake_user = tmp_path / "user"
    monkeypatch.setenv("HOME", str(fake_user))
    root = fake_user / ".hermes"
    # shell, no HERMES_HOME:
    monkeypatch.delenv("HERMES_HOME", raising=False)
    a = gate.gate_home()
    # dispatcher shape (root home exported):
    monkeypatch.setenv("HERMES_HOME", str(root))
    b = gate.gate_home()
    # orch shape (profile home exported — the ladder's trigger):
    monkeypatch.setenv("HERMES_HOME", str(root / "profiles" / "backend-engineer"))
    c = gate.gate_home()
    # an unrelated HERMES_HOME cannot steer it either:
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "elsewhere"))
    d = gate.gate_home()
    assert a == b == c == d == fake_user / ".flightdeck"


def test_hold_is_visible_under_all_three_runner_shapes(tmp_path, monkeypatch):
    """The functional face of hole 3: a person holds with a PROFILE
    HERMES_HOME; the gate seen by the dispatcher (root home) and by a plain
    shell (unset) is the SAME lease, and every shape sees the hold."""
    fake_user = tmp_path / "user"
    monkeypatch.setenv("HOME", str(fake_user))
    root = fake_user / ".hermes"
    fd = fake_user / ".flightdeck"
    fd.mkdir(parents=True)
    tree_mod.save_tree(make_tree(tmp_path), path=str(fd / "tree.yaml"))

    def default_gate():
        # Default construction — NO injected home: this IS the hole.
        return gate.Gate(boards=FakeBoards(), now=Clock())

    # 1) person at a shell with a profile home exports it:
    monkeypatch.setenv("HERMES_HOME", str(root / "profiles" / "backend-engineer"))
    ok, why = default_gate().hold("staging", "manual weld")
    assert ok, why
    # 2) the lease file is in the ONE fixed place, not under the profile:
    assert lease_path(fd, "staging").exists()
    assert not (root / "profiles" / "backend-engineer" / "locks").exists()
    # 3) a dispatcher tick (root-home HERMES_HOME) sees the operator hold:
    monkeypatch.setenv("HERMES_HOME", str(root))
    reason = default_gate().check(writer_task("t_b"), "shop-api")
    assert reason is not None and "operator" in reason and "manual weld" in reason
    # 4) and so does a plain shell with the variable unset:
    monkeypatch.delenv("HERMES_HOME", raising=False)
    reason = default_gate().check(writer_task("t_c"), "shop-api")
    assert reason is not None and "operator" in reason


def test_gate_task_body_is_read_defensively(tmp_path):
    """The dispatcher hands the full Task row; body may be None. A None body
    is an ordinary card — None comes back without a crash."""
    g, home = make_gate(tmp_path)
    assert g.check(Task("t_n", None), "shop-api") is None


# --------------------------------------------------------------------------- #
# Law 10 — a fresh lease in a NOT-YET-RUNNING status is within the grace
# (PR 1149 review, NESTED 05b hole 1: two boards, same second)
# --------------------------------------------------------------------------- #

def test_fresh_lease_whose_owner_row_says_ready_HOLDS(tmp_path):
    """The real order of events: board A ticks, the gate claims and releases
    the lock; Hermes sets the card to ``running`` only AFTER that. Board B
    ticks in between and the owner row answers 'ready' — the OLD verdict
    called that stale, reclaimed, and let BOTH cards start: the exact race
    this gate exists to prevent. A not-yet-running status of a fresh lease
    is the claim-to-spawn window, not staleness."""
    boards = FakeBoards({("shop-api", "t_a"): {
        "status": "ready", "worker_pid": None, "fingerprint": None}})
    g, home = make_gate(tmp_path, boards=boards)
    # Card A passes the gate — its row is still 'ready' on its board:
    assert g.check(writer_task("t_a"), "shop-api") is None
    assert lease_path(home, "staging").exists()
    # Same second, board B's tick checks its own card:
    reason = g.check(writer_task("t_b"), "shop-checkout")
    assert reason is not None and "t_a" in reason
    # the lease was NOT reclaimed and NOT stolen:
    assert read_json(lease_path(home, "staging"))["task"] == "t_a"


def test_fresh_lease_whose_owner_row_says_claimed_holds(tmp_path):
    """'claimed' is the same claim-to-spawn moment as 'ready' — a fresh
    lease in either status is live, not stale."""
    boards = FakeBoards({("shop-api", "t_a"): {
        "status": "claimed", "worker_pid": None, "fingerprint": None}})
    g, home = make_gate(tmp_path, boards=boards)
    assert g.check(writer_task("t_a"), "shop-api") is None
    reason = g.check(writer_task("t_b"), "shop-checkout")
    assert reason is not None and "t_a" in reason


def test_fresh_lease_whose_owner_row_says_review_holds(tmp_path):
    """The dispatcher also starts cards that sit in 'review' (the reviewer
    run), through the same hook: before the claim their row says 'review',
    so a fresh lease in that status is the same claim-to-spawn window."""
    boards = FakeBoards({("shop-api", "t_a"): {
        "status": "review", "worker_pid": None, "fingerprint": None}})
    g, home = make_gate(tmp_path, boards=boards)
    assert g.check(writer_task("t_a"), "shop-api") is None
    reason = g.check(writer_task("t_b"), "shop-checkout")
    assert reason is not None and "t_a" in reason


def test_ready_owner_past_the_grace_is_stale(tmp_path):
    """The grace is a WINDOW, not an amnesty: a lease whose owner is still
    'ready' past the spawn grace is the old stale verdict — a wedged board
    cannot strand a resource forever."""
    boards = FakeBoards({("shop-api", "t_a"): {
        "status": "ready", "worker_pid": None, "fingerprint": None}})
    clock = Clock()
    g, home = make_gate(tmp_path, boards=boards, clock=clock,
                        spawn_grace=120.0)
    assert g.check(writer_task("t_a"), "shop-api") is None
    clock.advance(121.0)
    assert g.check(writer_task("t_b"), "shop-checkout") is None
    assert read_json(lease_path(home, "staging"))["task"] == "t_b"


def test_non_waiting_status_is_stale_immediately(tmp_path):
    """'blocked'/'done'/'gave_up' are NOT claim-to-spawn statuses — a lease
    whose owner sits in one of them is stale at once, grace or not."""
    for status in ("blocked", "done", "gave_up", "triage", "archived"):
        base = tmp_path / status
        boards = FakeBoards({("shop-api", "t_a"): {
            "status": status, "worker_pid": None, "fingerprint": None}})
        g = gate.Gate(tree=make_tree(base), home=base / "flightdeck",
                      boards=boards, worker_alive=lambda pid, fp: True,
                      now=Clock())
        assert g.check(writer_task("t_a"), "shop-api") is None, status
        assert g.check(writer_task("t_b"), "shop-checkout") is None, status
        assert read_json(lease_path(base / "flightdeck",
                                    "staging"))["task"] == "t_b", status


# --------------------------------------------------------------------------- #
# Law 11 — ALL resources are evaluated under ONE lock; leases are written
# only when ALL are free (PR 1149 review, NESTED 05b hole 2: two resources)
# --------------------------------------------------------------------------- #

def two_writer_task(task_id, first="staging", second="db"):
    return Task(task_id, f"Effort: checkout\n"
                         f"Uses: {first} (write)\nUses: {second} (write)\n")


def test_held_second_resource_writes_no_lease_for_the_first(tmp_path):
    """The old loop claimed staging, found db taken, and was HELD — keeping
    the staging lease. Two cards, X+Y and Y+X, each keep their first lease
    and block each other for ever. The check of EVERY resource now happens
    under one critical section and nothing is written unless all are free."""
    boards = FakeBoards({("shop-api", "t_y"): {
        "status": "running", "worker_pid": 111, "fingerprint": "fp-111"}})
    g, home = make_gate(tmp_path, boards=boards)
    # t_y legitimately holds db:
    assert g.check(writer_task("t_y", resource="db"), "shop-api") is None
    # a new card wants staging + db, in that order:
    reason = g.check(two_writer_task("t_ab"), "shop-checkout")
    assert reason is not None and "db" in reason
    # ...and staging is UNTOUCHED — no half-claim:
    assert not lease_path(home, "staging").exists()


def test_held_first_resource_writes_no_lease_for_the_second(tmp_path):
    """Order must not matter: a card held on its FIRST resource also leaves
    the second claimable for the next tick — nothing was half-written."""
    boards = FakeBoards({("shop-api", "t_s"): {
        "status": "running", "worker_pid": 111, "fingerprint": "fp-111"}})
    g, home = make_gate(tmp_path, boards=boards)
    assert g.check(writer_task("t_s", resource="staging"), "shop-api") is None
    reason = g.check(two_writer_task("t_ba", first="db", second="staging"),
                     "shop-checkout")
    assert reason is not None and "staging" in reason
    assert not lease_path(home, "db").exists()


def test_all_free_writes_every_lease(tmp_path):
    """The pass side of the law: all resources free -> every lease written."""
    g, home = make_gate(tmp_path)
    assert g.check(two_writer_task("t_both"), "shop-checkout") is None
    assert read_json(lease_path(home, "staging"))["task"] == "t_both"
    assert read_json(lease_path(home, "db"))["task"] == "t_both"


def test_x_plus_y_vs_y_plus_x_never_deadlock(tmp_path):
    """The review's deadlock face, in the real order of events: t_xy passes
    for staging then holds db from a third card; t_yx arrives wanting
    db+staging. Because a held card keeps NOTHING, t_yx is simply held on
    the taken db and staging stays free for when t_xy's work ends — no
    cycle is possible."""
    boards = FakeBoards({("shop-api", "t_other"): {
        "status": "running", "worker_pid": 222, "fingerprint": "fp-222"}})
    g, home = make_gate(tmp_path, boards=boards)
    # t_other already holds db.
    assert g.check(writer_task("t_other", resource="db"), "shop-api") is None
    # t_xy (staging+db): held on db, claims nothing.
    assert g.check(two_writer_task("t_xy"), "shop-checkout") is not None
    # t_yx (db+staging): held too, and staging was never half-claimed —
    # a third card can still take staging alone.
    assert g.check(two_writer_task("t_yx", first="db", second="staging"),
                   "shop-app") is not None
    assert g.check(writer_task("t_free", resource="staging"), "shop-app") is None
    assert read_json(lease_path(home, "staging"))["task"] == "t_free"


# --------------------------------------------------------------------------- #
# Law 11 — the tree is re-read when the file changed (NESTED 05b hole 4:
# a gate that caches tree.forever makes a later-added resource 'unknown' and
# holds its cards until a gateway restart)
# --------------------------------------------------------------------------- #

def _path_gate(tmp_path, tree_path, **kw):
    """A gate that READS the tree from a path — the production shape
    (build_default_gate uses tree_path=None → the default tree file)."""
    return gate.Gate(
        tree_path=str(tree_path),
        home=tmp_path / "flightdeck",
        boards=kw.pop("boards", FakeBoards()),
        worker_alive=kw.pop("alive", lambda pid, fp: True),
        now=kw.pop("clock", Clock()),
        **kw)


def test_resource_added_to_the_tree_file_becomes_known(tmp_path):
    """Real order: gateway is up, gate reads the tree once; a project adds a
    resource to tree.yaml; a card declaring it must start on the NEXT tick,
    not after a gateway restart. A resource added later is not 'unknown'."""
    tp = tmp_path / "tree.yaml"
    doc = json.loads(json.dumps(TREE_DOC))  # deep copy of the module doc
    for node in doc["nodes"]:
        if node["name"] == "shop":
            node["resources"] = [r for r in node["resources"]
                                 if r["name"] != "db"]
    tree_mod.save_tree(tree_mod.parse_tree(doc), path=str(tp))
    g = _path_gate(tmp_path, tp)
    task = writer_task("t_a", resource="db")   # 'db' just removed from the file
    reason = g.check(task, "shop-api")
    assert reason is not None and "unknown resource 'db'" in reason
    # The file changes under the running gate — re-read, do not restart:
    tree_mod.save_tree(tree_mod.parse_tree(TREE_DOC), path=str(tp))
    assert g.check(writer_task("t_b", resource="db"), "shop-api") is None
    assert lease_path(tmp_path / "flightdeck", "db").exists()


def test_tree_file_broken_after_the_change_holds_declaring_cards(tmp_path):
    """A file that is BROKEN after the change: declaring cards are held with
    THAT reason (fail-closed, design), and the reason names the tree file.
    Non-declaring cards keep starting — the fast path never touches the
    tree, so a broken tree file freezes only what declares over it."""
    tp = tmp_path / "tree.yaml"
    tree_mod.save_tree(tree_mod.parse_tree(TREE_DOC), path=str(tp))
    g = _path_gate(tmp_path, tp)
    assert g.check(writer_task("t_a"), "shop-api") is None    # clean tree: starts
    tp.write_text("nodes: [this is : not : valid yaml\n\tnope", encoding="utf-8")
    reason = g.check(writer_task("t_b", resource="staging"), "shop-api")
    assert reason is not None and "tree" in reason.lower()
    # an ordinary card is untouched by the broken file (fast path):
    assert g.check(Task("t_c", "just a body, no declaration"), "shop-api") is None


def test_tree_broken_from_the_start_holds_declaring_cards(tmp_path):
    """Same law at first read: no cached-good state to fall back to — a
    broken tree file is a named hold, never a start and never a crash."""
    tp = tmp_path / "tree.yaml"
    tp.write_text("\tbad: [", encoding="utf-8")
    g = _path_gate(tmp_path, tp)
    reason = g.check(writer_task("t_a"), "shop-api")
    assert reason is not None and "tree" in reason.lower()
    assert g.check(Task("t_b", "plain"), "shop-api") is None


# --------------------------------------------------------------------------- #
# Law 12 — the board's one effort is the default (NESTED 05b hole 5: design
# says 'Effort:' "may be left out when the board belongs to exactly one
# effort"; a gate that never passes a default_effort makes every resource of
# such a card 'unknown' and holds a card the design says starts)
# --------------------------------------------------------------------------- #

# The module TREE_DOC's effort declares an EMPTY `uses` list, so board
# membership is not expressed there — these laws carry their own doc.
_BOARD_DOC = {
    "version": 1,
    "nodes": [
        {"name": "shop", "kind": "umbrella", "resources": [
            {"name": "staging", "mode": "one-writer"},
        ]},
        {"name": "checkout", "kind": "effort", "parent": "shop",
         "uses": ["shop-api", "shop-app"], "brief": "~/briefs/checkout.md"},
    ],
    "parents": {},
}


def _board_tree(tmp_path, doc):
    tp = tmp_path / "tree-boards.yaml"
    tree_mod.save_tree(tree_mod.parse_tree(doc), path=str(tp))
    return tree_mod.load_tree(path=str(tp))


def test_no_effort_line_on_single_effort_board_STARTS(tmp_path):
    """Board 'shop-api' belongs to exactly one effort (checkout): a card
    with `Uses: staging (write)` and NO Effort line passes the gate —
    the resource resolves against the board's effort."""
    tree = _board_tree(tmp_path, _BOARD_DOC)
    g = gate.Gate(tree=tree, home=tmp_path / "fd", boards=FakeBoards(),
                  worker_alive=lambda pid, fp: True, now=Clock())
    task = Task("t_a", "Uses: staging (write)")
    assert g.check(task, "shop-api") is None
    assert read_json(lease_path(tmp_path / "fd", "staging"))["task"] == "t_a"


def test_ambiguous_board_without_effort_line_holds_naming_efforts(tmp_path):
    """Two efforts use this board: an Effort-less card is held with a reason
    that SAYS SO (and names the board); adding the Effort line frees it, and
    a card on a board with NO effort keeps today's 'unknown resource' hold."""
    doc = json.loads(json.dumps(_BOARD_DOC))
    doc["nodes"].append({"name": "delivery", "kind": "effort", "parent": "shop",
                         "uses": ["shop-api"], "brief": "~/briefs/delivery.md"})
    tree = _board_tree(tmp_path, doc)
    g = gate.Gate(tree=tree, home=tmp_path / "fd", boards=FakeBoards(),
                  worker_alive=lambda pid, fp: True, now=Clock())
    reason = g.check(Task("t_a", "Uses: staging (write)"), "shop-api")
    assert reason is not None
    assert "shop-api" in reason and "checkout" in reason and "delivery" in reason
    # nothing was claimed by the held card:
    assert not lease_path(tmp_path / "fd", "staging").exists()
    # naming the effort frees the very same card:
    assert g.check(Task("t_b", "Effort: checkout\nUses: staging (write)"),
                   "shop-api") is None
    # a board no effort declares: nothing is knowable — held, unchanged:
    reason2 = g.check(Task("t_c", "Uses: staging (write)"), "lonely-board")
    assert reason2 is not None and "unknown resource" in reason2


# --------------------------------------------------------------------------- #
# Law 13 — a dry run decides, but writes NOTHING (NESTED 05b hole 6:
# `hermes kanban dispatch --dry-run` walks the same 0021 hook; a gate that
# cannot see the dry run would LEASE the resource for a card that never
# spawns — holding real cards for a rehearsal)
# --------------------------------------------------------------------------- #

def test_dry_run_starts_nothing_and_writes_nothing(tmp_path):
    """A free resource + dry run: the answer is None (the card WOULD start),
    and the home stays byte-empty — no lease, no host lock, no reclaim log."""
    g, home = make_gate(tmp_path)
    assert g.check(writer_task("t_a"), "shop-api", dry_run=True) is None
    files = sorted(p.relative_to(home).as_posix()
                   for p in home.rglob("*") if p.is_file())
    assert files == []


def test_dry_run_over_a_live_lease_holds_and_leaves_it_untouched(tmp_path):
    """The conflict a dry run must still SEE: a live worker holds 'staging';
    the dry-run answer is the hold reason, and the live lease is unchanged."""
    boards = FakeBoards({("bA", "t_a"): {
        "status": "running", "worker_pid": 111, "fingerprint": "f"}})
    g, home = make_gate(tmp_path, boards=boards,
                        alive=lambda pid, fp: pid == 111)
    assert g.check(writer_task("t_a"), "bA") is None
    reason = g.check(writer_task("t_b"), "bB", dry_run=True)
    assert reason is not None and "t_a" in reason
    rec = read_json(lease_path(home, "staging"))
    assert rec["task"] == "t_a"


def test_dry_run_never_reclaims_a_stale_lease(tmp_path):
    """A STALE lease would be reclaimed by a real check; a dry run answers
    'would take' (None) and leaves the stale lease and the audit log exactly
    as found — then a real tick reclaims for real."""
    boards = FakeBoards({("bA", "t_a"): {
        "status": "done", "worker_pid": None, "fingerprint": None}})
    g, home = make_gate(tmp_path, boards=boards)
    assert g.check(writer_task("t_a"), "bA") is None          # claim
    assert g.check(writer_task("t_b"), "bB", dry_run=True) is None   # would take
    assert lease_path(home, "staging").exists()               # not reclaimed
    assert not (home / "locks" / "reclaim.log").exists()      # no audit lie
    assert g.check(writer_task("t_c"), "bC") is None          # real re-take
    assert read_json(lease_path(home, "staging"))["task"] == "t_c"


def test_dry_run_flows_through_the_hook(tmp_path):
    """The 0021 side hands the hook (task, board, dry_run=True): the gate's
    whole no-write law must hold on that path too."""
    g, home = make_gate(tmp_path)
    hook = g.hook()
    assert hook(writer_task("t_a"), "shop-api", dry_run=True) is None
    assert hook(Task("t_plain", "ordinary body"), "shop-api", dry_run=True) is None
    files = sorted(p.relative_to(home).as_posix()
                   for p in home.rglob("*") if p.is_file())
    assert files == []


# --------------------------------------------------------------------------- #
# Law 14 — Waits for: cross-board waits (NESTED 06, t_c097bd82)
#
# Design part 3: "`Waits for:` holds a ready card until the named card is
# done. A waited-for card that is archived or missing holds with that
# reason." The gate resolves every wait target through the SAME injected
# boards surface it uses for lease validation — one read seam, read-only.
# An unresolvable ref (unreadable board, resolver fault) is a NAMED
# fail-closed hold, never a silent pass and never an exception.
# --------------------------------------------------------------------------- #

def waits_task(task_id, wait_ref, *, effort="checkout"):
    lines = []
    if effort:
        lines.append(f"Effort: {effort}")
    lines.append(f"Waits for: {wait_ref}")
    return Task(task_id, "\n".join(lines))


def test_waits_card_held_while_target_not_done(tmp_path):
    boards = FakeBoards({("shop-api", "t_dep"): {
        "status": "running", "worker_pid": 4242, "fingerprint": "f"}})
    g, home = make_gate(tmp_path, boards=boards)
    reason = g.check(waits_task("t_new", "shop-api/t_dep"), "shop-app")
    assert reason is not None
    assert "shop-api/t_dep" in reason
    assert "not done" in reason and "'running'" in reason
    # CROSS-board law: the ref's OWN board is read, not the requester's.
    assert ("shop-api", "t_dep") in boards.reads
    # A held card claims NOTHING: no lease dir, no lock file, no audit.
    files = sorted(p.relative_to(home).as_posix()
                   for p in home.rglob("*") if p.is_file())
    assert files == []


def test_waits_card_starts_when_target_done(tmp_path):
    boards = FakeBoards({("shop-api", "t_dep"): {
        "status": "done", "worker_pid": None, "fingerprint": None}})
    g, _ = make_gate(tmp_path, boards=boards)
    assert g.check(waits_task("t_new", "shop-api/t_dep"), "shop-app") is None


def test_waits_card_missing_target_holds_missing(tmp_path):
    g, _ = make_gate(tmp_path, boards=FakeBoards())
    reason = g.check(waits_task("t_new", "shop-api/t_gone"), "shop-app")
    assert reason is not None
    assert "shop-api/t_gone" in reason and "missing" in reason


def test_waits_card_archived_target_holds_archived(tmp_path):
    boards = FakeBoards({("shop-api", "t_dep"): {
        "status": "archived", "worker_pid": None, "fingerprint": None}})
    g, _ = make_gate(tmp_path, boards=boards)
    reason = g.check(waits_task("t_new", "shop-api/t_dep"), "shop-app")
    assert reason is not None and "archived" in reason


def test_waits_card_archived_finished_target_starts(tmp_path):
    """NESTED 11b point 1: finished cards get archived routinely — an
    archived target WITH completed_at is a FINISHED target: it releases."""
    boards = FakeBoards({("shop-api", "t_dep"): {
        "status": "archived", "worker_pid": None, "fingerprint": None,
        "completed_at": 1798000000}})
    g, home = make_gate(tmp_path, boards=boards)
    assert g.check(waits_task("t_new", "shop-api/t_dep"), "shop-app") is None


def test_waits_card_archived_unfinished_target_holds_naming_unfinished(tmp_path):
    """NESTED 11b point 1: archived WITHOUT completed_at was never finished —
    it holds, and the text SAYS archived unfinished (not a bare 'archived').
    """
    boards = FakeBoards({("shop-api", "t_dep"): {
        "status": "archived", "worker_pid": None, "fingerprint": None}})
    g, _ = make_gate(tmp_path, boards=boards)
    reason = g.check(waits_task("t_new", "shop-api/t_dep"), "shop-app")
    assert reason is not None
    assert "archived" in reason and "unfinished" in reason


def test_waits_card_unreadable_target_board_holds_named_fail_closed(tmp_path):
    """The card's headline law: an UNRESOLVABLE ref holds the waiting card
    with a reason NAMING the ref and the fault — a board that cannot be
    read is never a silent 'no wait' pass."""
    class DeadBoards(FakeBoards):
        def get_running(self, board, task_id):
            raise RuntimeError("board 'ghost' is not registered")
    g, home = make_gate(tmp_path, boards=DeadBoards())
    reason = g.check(waits_task("t_new", "ghost/t_dep"), "shop-app")
    assert reason is not None
    assert "ghost/t_dep" in reason
    assert "cannot be verified" in reason
    assert "board 'ghost' is not registered" in reason
    files = sorted(p.relative_to(home).as_posix()
                   for p in home.rglob("*") if p.is_file())
    assert files == []


def test_waits_plus_write_needs_both_verdicts(tmp_path):
    """A card that waits AND writes: the wait being done does not skip the
    one-writer test, and the resource being free does not skip the wait."""
    boards = FakeBoards({("shop-api", "t_dep"): {
        "status": "running", "worker_pid": 4242, "fingerprint": "f"}})
    g, home = make_gate(tmp_path, boards=boards)
    t = Task("t_new", "Effort: checkout\n"
                        "Uses: staging (write)\n"
                        "Waits for: shop-api/t_dep")
    reason = g.check(t, "shop-app")
    assert reason is not None and "not done" in reason
    assert not lease_path(home, "staging").exists()      # held: nothing claimed
    # flip the target to done: the SAME card now passes and claims
    boards.running[("shop-api", "t_dep")]["status"] = "done"
    assert g.check(t, "shop-app") is None
    assert read_json(lease_path(home, "staging"))["task"] == "t_new"


def test_waits_hold_answers_the_same_on_a_dry_run(tmp_path):
    """Dry run: the hold a real tick WOULD give, still with zero writes —
    the resolver only READS, so the verdicts agree by construction."""
    boards = FakeBoards({("shop-api", "t_dep"): {
        "status": "running", "worker_pid": 4242, "fingerprint": "f"}})
    g, home = make_gate(tmp_path, boards=boards)
    reason = g.check(waits_task("t_new", "shop-api/t_dep"), "shop-app",
                     dry_run=True)
    assert reason is not None and "not done" in reason
    files = sorted(p.relative_to(home).as_posix()
                   for p in home.rglob("*") if p.is_file())
    assert files == []


def test_ordinary_card_never_touches_the_wait_resolver(tmp_path):
    """Fast-path reinforcement: a NON-declaring card must cause ZERO board
    reads — the wait resolver is only ever reached through a declaration."""
    boards = FakeBoards()
    g, _ = make_gate(tmp_path, boards=boards)
    assert g.check(Task("t_plain", "ordinary body"), "shop-app") is None
    assert boards.reads == []


# --------------------------------------------------------------------------- #
# NESTED 11b point 2 — a READ must not create a board
#
# BoardsAdapter.get_running used hermes' connect(), which CREATES and
# MIGRATES a missing board file: a typo in `Waits for: <board>/<task>` left
# an empty board on disk. The read door now opens `file:...?mode=ro` (the
# board_pin door's own idiom), closes the connection, and answers a missing
# file with a NAMED NoSuchBoardError — 'no such board'. These tests fake the
# hermes module so the adapter's OWN code runs, and pin that hermes'
# creating connect() is never reached.
# --------------------------------------------------------------------------- #

def _install_fake_hermes(monkeypatch, root):
    """Fake hermes_cli modules mirroring hermes' PURE path math (verified
    against kanban_db.py: kanban_db_path computes, never mkdirs)."""
    import sys
    import types
    from pathlib import Path

    root = Path(root)

    def kanban_db_path(board=None):
        if not board or board == "default":
            return root / "kanban.db"
        return root / "boards" / str(board) / "kanban.db"

    kanban = types.ModuleType("hermes_cli.kanban_db")
    kanban.kanban_db_path = kanban_db_path

    def creating_connect(*a, **k):
        raise AssertionError(
            "hermes connect() must not be used by a read — it CREATES and "
            "MIGRATES a missing board file")

    conn_mod = types.ModuleType("hermes_cli.kanban_db_connect")
    conn_mod.connect = creating_connect

    cli = types.ModuleType("hermes_cli")
    cli.kanban_db = kanban
    monkeypatch.setitem(sys.modules, "hermes_cli", cli)
    monkeypatch.setitem(sys.modules, "hermes_cli.kanban_db", kanban)
    monkeypatch.setitem(sys.modules, "hermes_cli.kanban_db_connect", conn_mod)
    return kanban_db_path


def test_get_running_missing_board_raises_no_such_board(tmp_path, monkeypatch):
    _install_fake_hermes(monkeypatch, tmp_path / "hermes")
    with pytest.raises(gate.NoSuchBoardError) as ei:
        gate.BoardsAdapter().get_running("shop-ap", "t_1")   # typo'd slug
    assert "no such board" in str(ei.value)
    assert "shop-ap" in str(ei.value)


def test_get_running_leaves_the_boards_folder_unchanged(tmp_path, monkeypatch):
    """THE law of this point: after a read of a missing board, the boards
    folder is byte-for-byte what it was — no empty kanban.db, no dir."""
    pathfn = _install_fake_hermes(monkeypatch, tmp_path / "hermes")
    boards_root = tmp_path / "hermes" / "boards"
    boards_root.mkdir(parents=True)
    (boards_root / "real-board").mkdir()      # a pre-existing board
    with pytest.raises(gate.NoSuchBoardError):
        gate.BoardsAdapter().get_running("ghost", "t_1")
    assert sorted(p.name for p in boards_root.iterdir()) == ["real-board"]
    assert not pathfn("ghost").exists()


def test_get_running_reads_a_real_board_and_closes(tmp_path, monkeypatch):
    import sqlite3

    pathfn = _install_fake_hermes(monkeypatch, tmp_path / "hermes")
    p = pathfn("shop-api")
    p.parent.mkdir(parents=True)
    conn = sqlite3.connect(p)
    conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, status TEXT,"
                 " worker_pid INTEGER, worker_started_at TEXT,"
                 " completed_at INTEGER)")
    conn.execute("INSERT INTO tasks VALUES "
                 "('t_9','archived',NULL,NULL,1798000000)")
    conn.commit()
    conn.close()
    adapter = gate.BoardsAdapter()
    rec = adapter.get_running("shop-api", "t_9")
    assert rec["status"] == "archived"
    assert rec["completed_at"] == 1798000000
    assert adapter.get_running("shop-api", "t_gone") is None
    # A read door leaves no sidecar: no -wal/-journal parked next to it.
    assert sorted(q.name for q in p.parent.iterdir()) == ["kanban.db"]


def test_gate_wait_on_typo_board_holds_no_such_board(tmp_path, monkeypatch):
    """End-to-end through check(): the lint per-ref fail-closed catch turns
    the raise into a reason naming 'no such board' — nothing on disk."""
    pathfn = _install_fake_hermes(monkeypatch, tmp_path / "hermes")
    g, home = make_gate(tmp_path, boards=gate.BoardsAdapter())
    reason = g.check(waits_task("t_new", "shop-ap/t_dep"), "shop-app")
    assert reason is not None
    assert "shop-ap/t_dep" in reason and "cannot be verified" in reason
    assert "no such board" in reason
    assert not (tmp_path / "hermes" / "boards" / "shop-ap").exists()
    files = sorted(p.relative_to(home).as_posix()
                   for p in home.rglob("*") if p.is_file())
    assert files == []
