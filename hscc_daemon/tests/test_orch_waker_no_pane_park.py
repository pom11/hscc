"""t_a5970748 — the PERSISTENT NO-PANE PARK: a board whose delivery target has
been CONFIRMED pane-less (zero panes, measured) and has ALREADY failed
``fail_threshold`` consecutive attempts stops being retried forever.

Measured on the live daemon: board ``orchpad`` emitted 4,653 audit lines
(matching family: ``failed: no tmux pane running a Hermes REPL for profile
'orchpad-orch'``), 0 successes, 2,977 inter-failure gaps of exactly 30 s —
t_f1122b7a's backoff armed every third attempt, expired after 900 s, and the
metronome resumed. Six events sat in ``pending`` the entire time, re-sent,
never delivered, never dropped. Retry-without-terminal-state is the defect:
one bad owner mapping (board ``orchpad`` -> a profile with no pane) became a
permanent per-30 s storm instead of one alarm.

The terminal rule (the class fix — it applies to EVERY board, not just a
remapped one):

  * trigger — a send fails AT the moment ``fail_threshold`` consecutive
    failures are reached AND the pane sweep CONFIRMS zero panes for the
    resolved target: ONE alarm, the batch ADVANCES (drains, watermark already
    passed — the shipped precedent of the two retirement skips), and the
    retry clock NEVER re-arms;
  * terminal gate — every future matured batch on a parked board drains
    instead of attempting: no inject call, no audit line, no wake claim;
  * release — positive evidence only: the probe SEES a pane for the parked
    profile, or the resolved target is no longer the parked one (an
    ``orch_map`` remap, the operator's answer to this very incident,
    releases on its very next tick);
  * fail-open everywhere else — a sweep that cannot see (no repl module, a
    raising sweep) or a probe that reports a pane PRESENT keeps the
    windowed-retry path verbatim: an operator's own pane, briefly gone,
    must still get its batch when it returns.

Offline like every other waker suite: tmp boards/state, an injected clock,
seam stubs. No tmux, no live board, no real ``~/.hscc``/``~/.hermes``.
"""

import logging
import os
import sqlite3

import pytest

from hscc_daemon import orch_waker as ow

NOW = 1_800_000_000
FIRST = NOW + 10          # the scan tick that batches the first event
ATTEMPT1 = FIRST + ow.DEBOUNCE_S + 5    # batch matured, nothing sent yet
STEP = ow.POLL_S          # the live storm cadence: one retry per poll
BOARD = "orchpad"
TARGET = "orchpad-orch"   # the bad mapping this incident was about
NEW_TARGET = "hscc-orch"  # the remap the operator's answer names
TASK = "t_65f0bc52"

SCHEMA = """
CREATE TABLE tasks (
    id TEXT PRIMARY KEY, title TEXT, assignee TEXT, status TEXT,
    claim_lock TEXT, claim_expires INTEGER, worker_pid INTEGER,
    current_run_id INTEGER);
CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT,
  run_id INTEGER, kind TEXT, payload TEXT, created_at INTEGER);
CREATE TABLE task_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT,
  profile TEXT, status TEXT, outcome TEXT, started_at INTEGER, ended_at INTEGER);
CREATE TABLE kanban_notify_subs (id INTEGER PRIMARY KEY AUTOINCREMENT, channel
  TEXT, thread_id TEXT, task_id TEXT, notifier_profile TEXT, event TEXT,
  min_run INTEGER NOT NULL DEFAULT 0, last_event_id INTEGER NOT NULL DEFAULT 0,
  last_run INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1,
  created_at INTEGER, updated_at INTEGER);
CREATE TABLE kanban_links (parent_id TEXT NOT NULL, child_id TEXT NOT NULL,
  PRIMARY KEY (parent_id, child_id));
CREATE TABLE kanban_workers (id TEXT PRIMARY KEY, pid INTEGER, status TEXT,
  started_at INTEGER, last_heartbeat INTEGER);
CREATE TABLE task_comments (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT,
  author TEXT, body TEXT, created_at INTEGER);
CREATE TABLE task_attachments (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT,
  stored_name TEXT, content_type TEXT, size INTEGER, sha256 TEXT,
  uploaded_by TEXT, uploaded_at INTEGER);
CREATE TABLE kanban_wake_claims (
    profile       TEXT NOT NULL,
    task_id       TEXT NOT NULL,
    event_id      INTEGER NOT NULL,
    emitter       TEXT NOT NULL,
    claimed_at    INTEGER NOT NULL,
    confirmed_at  INTEGER,
    PRIMARY KEY (profile, task_id, event_id));
"""


# ── fixtures / helpers ──────────────────────────────────────────────────────

@pytest.fixture
def state_path(tmp_path):
    return str(tmp_path / "hscc-state" / "orch_waker.json")


def make_board(path, tasks=()):
    path = str(path)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.executemany(
        "INSERT INTO tasks (id, title, assignee, status, claim_lock, "
        "claim_expires, worker_pid, current_run_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [(t[0], t[1], "backend-engineer", "ready", None, None, None, None)
         for t in tasks])
    conn.commit()
    conn.close()
    return path


def add_events(path, events):
    conn = sqlite3.connect(str(path))
    conn.executemany(
        "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        [(t, r, k, p, NOW) for (t, r, k, p) in events])
    conn.commit()
    conn.close()


class FailingInject:
    """The storm made code: every attempt raises exactly what repl_inject
    raises for a missing pane, and every call is counted."""

    def __init__(self):
        self.calls = []

    def __call__(self, board, msg):
        self.calls.append((board, msg))
        raise RuntimeError(
            f"no tmux pane running a Hermes REPL for profile '{TARGET}' "
            "(found: hscc-orch@0:1.4).")


class StubInject:
    def __init__(self, ok=True):
        self.calls = []
        self.ok = ok

    def __call__(self, board, msg):
        self.calls.append((board, msg))
        return self.ok


class RecordingClaims:
    """The wake-claim table's four methods, recording every call."""

    def __init__(self):
        self.calls = []

    def _rec(self, name, db, profile, idents):
        self.calls.append((name, str(profile)))
        return []

    def suppressions(self, db, profile, idents):
        self._rec("suppressions", db, profile, idents)
        return []

    def take(self, db, profile, idents):
        self._rec("take", db, profile, idents)
        # the REAL table's take answers with the KEYS it now holds
        # ((task_id, event_id) — see _claim_key); a fake returning the raw
        # idents reads as "claimed nothing" and every entry drops as owed to
        # the other emitter (batch silently empties, inject never runs).
        return {(i[0], i[3]) for i in idents}

    def confirm(self, db, profile, idents):
        self._rec("confirm", db, profile, idents)

    def release(self, db, profile, idents):
        self._rec("release", db, profile, idents)


def queue(db, state_path, task, t):
    """One event onto the board + the scan tick at ``t`` that sees it.

    Returns the moment that batch is ELIGIBLE (aged past ``debounce_s``).
    """
    add_events(db, [(task, 1, "completed", None)])
    ow.tick(now=t, boards={BOARD: db}, state_path=state_path)
    return t + (ow.DEBOUNCE_S + 5)


def pending_n(state_path):
    return len(ow.load_state(state_path)["pending"].get(BOARD) or [])


def park_rec(state_path):
    return ow.paneless_state(ow.load_state(state_path)).get(BOARD)


def fail_n(state_path, board=BOARD):
    return (ow.fail_state(ow.load_state(state_path)) or {}).get(board)


def seeded(state_path):
    """The board, tail-started, with one batch already queued.

    NOT optional: the tail-start tick is what stamps the watermark — without
    it the first batch is swallowed as pre-existing backlog and every
    assertion below reads 'the gate never fired' for a reason that has
    nothing to do with the gate.
    """
    db = make_board(os.path.join(os.path.dirname(state_path), "boards",
                                 BOARD, "kanban.db"),
                    tasks=[(TASK, "orchpad storm fixture card")])
    ow.tick(now=NOW, boards={BOARD: db}, state_path=state_path)
    add_events(db, [(TASK, 1, "completed", None)])
    ow.tick(now=FIRST, boards={BOARD: db}, state_path=state_path)
    return db


def run_attempts(state_path, inject, claims, target=TARGET, no_pane=None):
    """Fire the matured batch once per POLL_S, threshold-many times — the
    exact live storm cadence — and return the clock just past the last
    attempt. ``no_pane`` rides EVERY attempt: the terminal rule may only
    fire on the attempt that crosses the threshold, but the live daemon
    (run_tick) passes the seam on every tick, and the tests must not model
    a wiring that does not exist.
    """
    t = ATTEMPT1
    for _ in range(ow.DEFAULT_FAIL_THRESHOLD):
        ow.tick(now=t, boards={BOARD: db_of(state_path)}, inject=inject,
                has_orch=lambda b: target, wake_claim=claims,
                wake_ledger=lambda *a: {}, no_pane=no_pane,
                state_path=state_path)
        t += STEP
    return t


def db_of(state_path):
    return os.path.join(os.path.dirname(state_path), "boards", BOARD,
                        "kanban.db")


# ── the class fix: ONE alarm, then STOP ─────────────────────────────────────

def test_one_alarm_then_stops(state_path, caplog):
    """THE card's gate pin. Three failures at the 30 s cadence park the
    board; from there, a simulated hour of 30 s polls produces ZERO further
    inject calls, pending drains, and exactly ONE alarm.

    Pre-fix this test bites twice: the 4th+ polls re-enter inject (windowed
    retry re-arms every backoff_s), and pending never drains.
    """
    seeded(state_path)
    inject, claims = FailingInject(), RecordingClaims()
    with caplog.at_level(logging.WARNING, logger=ow.LOG.name):
        t = run_attempts(state_path, inject, claims,
                         no_pane=lambda p: True)
        assert len(inject.calls) == ow.DEFAULT_FAIL_THRESHOLD
        assert pending_n(state_path) == 0            # batch ADVANCED
        # An hour of further polls (120 of them) — the window an old backoff
        # would have expired INSIDE, resuming the storm.
        for _ in range(120):
            ow.tick(now=t, boards={BOARD: db_of(state_path)}, inject=inject,
                    has_orch=lambda b: TARGET, wake_claim=claims,
                    wake_ledger=lambda *a: {}, no_pane=lambda p: True,
                    state_path=state_path)
            t += STEP
    assert len(inject.calls) == ow.DEFAULT_FAIL_THRESHOLD   # 3, still
    parked = [r for r in caplog.records
              if "PARKED" in r.getMessage()]
    assert len(parked) == 1, "exactly ONE alarm, not one per window"
    rec = park_rec(state_path)
    assert rec["reason"] == ow.REASON_NO_PANE_PERSISTENT
    assert rec["profile"] == TARGET
    assert fail_n(state_path) is None                # no timer left to expire


def test_parked_board_advances_new_events_without_attempt(state_path):
    """A NEW event on a parked board: it batches, matures, and DRAINS — no
    inject call at all (the gate sits before the claim, so a board that
    will not speak claims nothing)."""
    seeded(state_path)
    inject, claims = FailingInject(), RecordingClaims()
    t = run_attempts(state_path, inject, claims, no_pane=lambda p: True)
    n0 = len(inject.calls)

    eligible = queue(db_of(state_path), state_path, "t_new00001", t + 5)
    rep = {}
    ow.tick(now=eligible, boards={BOARD: db_of(state_path)}, inject=inject,
            has_orch=lambda b: TARGET, wake_claim=claims,
            wake_ledger=lambda *a: {}, no_pane=lambda p: True,
            report=rep, state_path=state_path)
    assert len(inject.calls) == n0                   # nothing attempted
    assert pending_n(state_path) == 0                # drained
    # a board that will not speak claims NOTHING new (gate sits before the
    # claim, exactly like the retirement skips):
    takes = [c for c in claims.calls if c[0] == "take"]
    assert len(takes) == ow.DEFAULT_FAIL_THRESHOLD
    # fail-LOUD: the skip leaves the module on the paneless channel
    assert any(e["reason"] == ow.REASON_NO_PANE_PERSISTENT
               for e in rep.get("paneless", []))


def test_new_batches_within_the_announce_window_do_not_re_alarm(state_path,
                                                                caplog):
    """The alarm discipline: the park alarm is ONE line; further covered
    batches re-announce only once per ``backoff_s`` window — the shipped
    paneless-skip rhythm, never a per-tick metronome."""
    seeded(state_path)
    inject, claims = FailingInject(), RecordingClaims()
    t = run_attempts(state_path, inject, claims, no_pane=lambda p: True)
    with caplog.at_level(logging.WARNING, logger=ow.LOG.name):
        for i in range(3):                            # minutes apart,
            eligible = queue(db_of(state_path), state_path,             # within
                             f"t_more{i:04d}", t + 5)                   # window
            ow.tick(now=eligible, boards={BOARD: db_of(state_path)},
                    inject=inject, has_orch=lambda b: TARGET,
                    wake_claim=claims, wake_ledger=lambda *a: {},
                    no_pane=lambda p: True, state_path=state_path)
            t += 60
    still = [r for r in caplog.records if "still no pane" in r.getMessage()]
    assert still == []                               # whole window: silent
    assert len(inject.calls) == ow.DEFAULT_FAIL_THRESHOLD


def test_seen_pane_releases_and_the_next_batch_delivers(state_path):
    """Release needs POSITIVE evidence: once the probe SEES a pane, the next
    matured batch attempts, and a success clears the park record."""
    seeded(state_path)
    inject, claims = FailingInject(), RecordingClaims()
    t = run_attempts(state_path, inject, claims, no_pane=lambda p: True)
    assert park_rec(state_path)

    stub = StubInject(ok=True)                       # pane is back, inject ok
    eligible = queue(db_of(state_path), state_path, "t_back0001", t + 5)
    ow.tick(now=eligible, boards={BOARD: db_of(state_path)}, inject=stub,
            has_orch=lambda b: TARGET, wake_claim=claims,
            wake_ledger=lambda *a: {}, no_pane=lambda p: False,
            state_path=state_path)
    assert len(stub.calls) == 1                      # delivered
    assert park_rec(state_path) is None              # record cleared


def test_remapped_target_releases_the_park_immediately(state_path):
    """The operator's answer for THIS incident: an ``orch_map`` edit that
    resolves the board to a different owner releases the stale park on the
    very next tick — no probe answer is even needed."""
    seeded(state_path)
    inject, claims = FailingInject(), RecordingClaims()
    t = run_attempts(state_path, inject, claims, no_pane=lambda p: True)
    assert park_rec(state_path)["profile"] == TARGET

    stub = StubInject(ok=True)
    eligible = queue(db_of(state_path), state_path, "t_remap01", t + 5)
    ow.tick(now=eligible, boards={BOARD: db_of(state_path)}, inject=stub,
            has_orch=lambda b: NEW_TARGET, wake_claim=claims,
            wake_ledger=lambda *a: {}, no_pane=lambda p: True,
            state_path=state_path)
    assert len(stub.calls) == 1                      # attempted at NEW owner
    assert park_rec(state_path) is None


def test_confirmed_absent_below_threshold_still_retries(state_path):
    """PERSISTENCE is the second half. ONE failure plus a confirmed
    zero-pane sweep must NOT park — an operator's own pane, briefly gone,
    must still get its batch when it returns (the (A)-alone quadrant of
    t_7b2d3dba, preserved)."""
    seeded(state_path)
    inject, claims = FailingInject(), RecordingClaims()
    ow.tick(now=ATTEMPT1, boards={BOARD: db_of(state_path)}, inject=inject,
            has_orch=lambda b: TARGET, wake_claim=claims,
            wake_ledger=lambda *a: {}, no_pane=lambda p: True,
            state_path=state_path)
    assert len(inject.calls) == 1
    assert park_rec(state_path) is None              # not terminal yet
    assert pending_n(state_path) == 1                # batch kept, retry path


# ── fail-open: unknown is NEVER terminal ────────────────────────────────────

@pytest.mark.parametrize("verdict", [None, False])
def test_unknown_or_present_probe_keeps_the_windowed_retry(state_path,
                                                           verdict):
    """Blind (None) or a pane PRESENT (False): the t_f1122b7a windowed
    backoff is untouched — pending stays, the fail counter arms, the board
    re-attempts on its window (the pre-fix behaviour, correct in THIS
    quadrant)."""
    seeded(state_path)
    inject, claims = FailingInject(), RecordingClaims()
    t = run_attempts(state_path, inject, claims)      # blind: no seam
    # ... first 3 attempts ran WITHOUT a probe seam (blind) -> old path:
    assert len(inject.calls) == ow.DEFAULT_FAIL_THRESHOLD
    assert park_rec(state_path) is None
    assert (fail_n(state_path) or {}).get("n") == ow.DEFAULT_FAIL_THRESHOLD
    assert pending_n(state_path) == 1

    # And WITH an explicit blind/present seam, the same: no park.
    rep = {}
    ow.tick(now=t, boards={BOARD: db_of(state_path)}, inject=inject,
            has_orch=lambda b: TARGET, wake_claim=claims,
            wake_ledger=lambda *a: {}, no_pane=lambda p: verdict,
            report=rep, state_path=state_path)
    assert park_rec(state_path) is None
    assert "backoff" in rep                          # window named, as before


def test_a_raising_probe_is_unknown_not_absent(state_path):
    """A probe that raises proves nothing — the board must NOT park on a
    failure it cannot ground."""
    seeded(state_path)
    inject, claims = FailingInject(), RecordingClaims()

    def boom(profile):
        raise RuntimeError("no socket")

    t = ATTEMPT1
    for _ in range(ow.DEFAULT_FAIL_THRESHOLD):
        ow.tick(now=t, boards={BOARD: db_of(state_path)}, inject=inject,
                has_orch=lambda b: TARGET, wake_claim=claims,
                wake_ledger=lambda *a: {}, no_pane=boom, state_path=state_path)
        t += STEP
    assert park_rec(state_path) is None
    assert (fail_n(state_path) or {}).get("n") == ow.DEFAULT_FAIL_THRESHOLD


# ── the probe seam itself (checker wiring) ──────────────────────────────────

class FakeRepl:
    def __init__(self, panes=(), raises=None, inject_raises=None):
        self.panes = list(panes)
        self.raises = raises
        self.inject_raises = inject_raises
        self.sweeps = 0
        self.injects = []

    def hermes_panes(self):
        self.sweeps += 1
        if self.raises is not None:
            raise self.raises
        return list(self.panes)

    def inject(self, profile, text, mode="auto"):
        self.injects.append((profile, text, mode))
        if self.inject_raises is not None:
            raise self.inject_raises


def pane(profile, target="0:1.0"):
    return {"pane": "%" + target, "target": target, "tty": "/dev/ttys0",
            "profile": profile, "cmd": f"hermes -p {profile} chat"}


def test_probe_reads_true_false_none_off_the_same_sweep():
    repl = FakeRepl(panes=[pane("hscc-orch")])
    check = ow.make_paneless_checker(repl=repl)
    assert check.probe("hscc-orch") is False          # a pane is SEEN
    assert check.probe("orchpad-orch") is True        # measured zero
    assert check.probe("") is None                    # no profile, no fact
    assert repl.sweeps == 1                           # ONE sweep, memoised
    assert check(BOARD, "orchpad-orch") is None       # not retired/legacy —
    # the expectation half still says "expected"; parking is the tick's call,
    # not the checker's.


def test_a_blind_sweep_probes_none_never_true():
    repl = FakeRepl(raises=RuntimeError("two servers, refusing to guess"))
    check = ow.make_paneless_checker(repl=repl)
    assert check.probe("orchpad-orch") is None        # unknown, never absent
    assert check(BOARD, "orchpad-orch") is None       # blindness never skips


def test_run_tick_wires_the_probe_off_the_default_checker(tmp_path):
    """End-to-end wiring pin: ``run_tick`` (no injected ``inject``) builds
    the default checker and passes ITS ``.probe`` — so the terminal rule
    fires from the daemon's real call shape, with a tmp-rooted
    everything. No tmux, no live ``~/.hscc``/``~/.hermes``."""
    st = str(tmp_path / "state" / "orch_waker.json")
    db = seeded_from(tmp_path, st)
    repl = FakeRepl(panes=[])                          # zero panes, measured
    repl.inject_raises = RuntimeError(
        f"no tmux pane running a Hermes REPL for profile '{TARGET}'")
    pdir = tmp_path / "profiles" / TARGET
    pdir.mkdir(parents=True)                           # NOT retired: no SOUL
    for i in range(ow.DEFAULT_FAIL_THRESHOLD):
        ow.run_tick(now=ATTEMPT1 + i * STEP, boards={BOARD: db},
                    state_path=st,
                    paused_path=str(tmp_path / "paused.json"),
                    profiles_dir=str(tmp_path / "profiles"),
                    hermes_home=str(tmp_path / "hermes-home"),
                    repl=repl,
                    audit_path=str(tmp_path / "audit.jsonl"),
                    hscc_dir=str(tmp_path / "hscc"))
    rec = park_rec(st)
    assert rec is not None and rec["reason"] == ow.REASON_NO_PANE_PERSISTENT
    assert rec["profile"] == TARGET
    assert len(repl.injects) == ow.DEFAULT_FAIL_THRESHOLD   # exactly 3 sends


def seeded_from(tmp_path, state_path):
    db = make_board(str(tmp_path / "boards" / BOARD / "kanban.db"),
                    tasks=[(TASK, "run_tick wiring fixture")])
    ow.tick(now=NOW, boards={BOARD: db}, state_path=state_path,
            boards_dir=str(tmp_path / "boards"))
    add_events(db, [(TASK, 1, "completed", None)])
    ow.tick(now=FIRST, boards={BOARD: db}, state_path=state_path,
            boards_dir=str(tmp_path / "boards"))
    return db


def test_plain_callable_paneless_gets_no_probe(state_path):
    """A caller that brings its own ``paneless`` function (no ``.probe``
    attribute) keeps the pre-t_a5970748 behaviour verbatim: the wiring's
    ``getattr(paneless, "probe", None)`` answers None, and with no probe
    the terminal rule can never fire — windowed retry, as before."""
    seeded(state_path)
    plain = lambda b, t: None                         # noqa: E731
    probe = getattr(plain, "probe", None)             # None — no probe
    assert probe is None
    inject, claims = FailingInject(), RecordingClaims()
    t = ATTEMPT1
    for _ in range(ow.DEFAULT_FAIL_THRESHOLD):
        ow.tick(now=t, boards={BOARD: db_of(state_path)}, inject=inject,
                has_orch=lambda b: TARGET, wake_claim=claims,
                wake_ledger=lambda *a: {}, paneless=plain, no_pane=probe,
                state_path=state_path)
        t += STEP
    assert park_rec(state_path) is None
    assert (fail_n(state_path) or {}).get("n") == ow.DEFAULT_FAIL_THRESHOLD
    assert pending_n(state_path) == 1
