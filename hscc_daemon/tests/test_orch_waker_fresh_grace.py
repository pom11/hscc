"""t_fa5c6ab5 (FIX W2-4) — the FIRST-RUN GRACE: a never-paned fresh
``<board>-orch`` backs off instead of retrying forever, WITHOUT losing the
wakes it earned while it had no pane.

Measured by the W2 e2e (t_3f1d6772, probe ``waker_mapping``):
``make_paneless_checker(repl=no panes)('<board>','<board>-orch')`` returned
``None`` for a freshly ``project new``-created profile — the never-paned new
orch was NOT skipped, it stayed on the retry path forever. That is exactly how
the orchpad -> orchpad-orch ~2200-failed-wake loop was BORN (t_a5970748):
``project new`` creates board + profile by convention, pane-liveness depends
on an undocumented manual step, and the waker retries until someone opens a
pane.

The fix splits what t_7b2d3dba had kept as ONE consequence:

  * VERDICT: zero panes + NO retirement record + profile directory created
    inside the grace window -> the new reason ``fresh-orch-grace``.
  * CONSEQUENCE: DEFER, not drain. The batch stays in ``pending`` (a drain
    would drop wakes that become deliverable the moment the operator opens
    the pane the ``project new`` checklist names); nothing is attempted —
    no inject, no audit line, no wake claim, no failure-count tick.
  * BOUNDED twice over: a pane appearing, or the directory ageing past
    ``fresh_grace_s`` (config knob; 0 disables), after which the normal
    retry/backoff owns the board. Grace is never a permanent mute.

Offline like every other waker suite: tmp boards/profiles, injected clocks,
a stub repl. No tmux, no live board, no real ``~/.hscc``/``~/.hermes``.
"""

import json
import os
import sqlite3

import pytest

from hscc_daemon import orch_waker as ow

NOW = 1_800_000_000
DELIVER = NOW + 100          # past DEBOUNCE_S of a batch started at NOW+10
BOARD = "w2probe"
TARGET = "w2probe-orch"      # what ow.orch_name("w2probe") resolves to
TASK = "t_0f1e2d3c"
DAY = 86_400

# Same board-DB shape as the sibling suites: the dispatcher's OWN claim
# columns present, so a write into the dispatch path would be VISIBLE.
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
CREATE TABLE task_attachments (id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_id TEXT, stored_name TEXT, content_type TEXT, size INTEGER,
  sha256 TEXT, uploaded_by TEXT, uploaded_at INTEGER);
CREATE TABLE kanban_wake_claims (
    profile       TEXT NOT NULL,
    task_id       TEXT NOT NULL,
    event_id      INTEGER NOT NULL,
    emitter       TEXT NOT NULL,
    claimed_at    INTEGER NOT NULL,
    confirmed_at  INTEGER,
    PRIMARY KEY (profile, task_id, event_id));
"""


@pytest.fixture
def state_path(tmp_path):
    return str(tmp_path / "hscc-state" / "orch_waker.json")


def make_board(path, tasks=(), events=()):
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
    conn.executemany(
        "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        [(t, r, k, p, NOW) for (t, r, k, p) in events])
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


def seeded(tmp_path, state_path, soul=True):
    """Tail-start the board (stamps the watermark, no backlog flood)."""
    db = make_board(tmp_path / BOARD / "kanban.db", tasks=[(TASK, "card")])
    ow.tick(now=NOW, boards={BOARD: db}, state_path=state_path)
    add_events(db, [(TASK, 1, "completed", None)])
    ow.tick(now=NOW + 10, boards={BOARD: db}, state_path=state_path)
    return db


def audit_lines(path):
    if not os.path.exists(str(path)):
        return []
    with open(str(path)) as f:
        return [json.loads(line) for line in f if line.strip()]


def pane(profile, target="0:1.0"):
    return {"pane": "%" + target, "target": target, "tty": "/dev/ttys0",
            "profile": profile, "cmd": f"hermes -p {profile} chat"}


def pending_n(state_path, board=BOARD):
    return len(ow.load_state(state_path)["pending"].get(board) or [])


def skip_rec(state_path, board=BOARD):
    return ow.paneless_state(ow.load_state(state_path)).get(board)


# ── 1. the pure verdict ──────────────────────────────────────────────────────

def test_fresh_grace_skips_only_with_zero_panes():
    assert ow.paneless_reason(0, fresh_grace=True) == ow.REASON_FRESH_GRACE
    assert ow.paneless_reason(1, fresh_grace=True) is None
    assert ow.paneless_reason(0, fresh_grace=False) is None


def test_fresh_grace_never_outranks_a_retirement_record():
    """Retirement is PERMANENT and stronger; grace is transient evidence. A
    retired profile that also looks fresh (re-created directory) is still
    attributed to the retirement, not to the grace."""
    assert ow.paneless_reason(
        0, retired=True, fresh_grace=True) == ow.REASON_RETIRED_PROFILE
    assert ow.paneless_reason(
        0, legacy_identity=True, fresh_grace=True) == ow.REASON_LEGACY_IDENTITY


# ── 2. profile_age_seconds ───────────────────────────────────────────────────

def test_a_real_new_directory_reads_fresh(tmp_path):
    pdir = tmp_path / "profiles"
    (pdir / TARGET).mkdir(parents=True)
    age = ow.profile_age_seconds(TARGET, profiles_dir=str(pdir))
    assert age is not None and age < 60


def test_backdated_birthtime_reads_old_via_stat_seam(tmp_path):
    pdir = tmp_path / "profiles"
    pdir.mkdir()

    class St:
        st_birthtime = NOW - 2 * DAY

    age = ow.profile_age_seconds(TARGET, profiles_dir=str(pdir), now=NOW,
                                 _stat=lambda p: St())
    assert age == pytest.approx(2 * DAY)


def test_no_birthtime_field_falls_back_to_mtime():
    class St:
        st_mtime = NOW - DAY

    age = ow.profile_age_seconds("x", profiles_dir="/p", now=NOW,
                                 _stat=lambda p: St())
    assert age == pytest.approx(DAY)


def test_missing_directory_is_unknown_not_zero(tmp_path):
    assert ow.profile_age_seconds(
        "ghost", profiles_dir=str(tmp_path / "none"), now=NOW) is None


# ── 3. the checker wiring ────────────────────────────────────────────────────

class FakeRepl:
    """The repl_inject parity module: a pane inventory plus delivery. An
    inject here means the grace FAILED to defer — it records and refuses like
    a pane-less tmux so the assertion below fails loudly, not silently."""

    def __init__(self, panes=()):
        self.panes = list(panes)
        self.injects = []

    def hermes_panes(self):
        return list(self.panes)

    def inject(self, profile, text, mode="auto"):
        self.injects.append((profile, text, mode))
        raise RuntimeError("no tmux pane running a Hermes REPL for "
                           f"profile '{profile}'")


def make_checker(tmp_path, panes, age):
    pdir = tmp_path / "profiles"
    (pdir / TARGET).mkdir(parents=True, exist_ok=True)
    return ow.make_paneless_checker(
        profiles_dir=str(pdir), repl=FakeRepl(panes=panes),
        _profile_age=lambda *a, **k: age)


def test_fresh_never_paned_profile_now_gets_a_reason(tmp_path):
    """The W2 probe's exact call — checker(no panes)(board, '<board>-orch') —
    no longer answers None for a freshly created profile."""
    check = make_checker(tmp_path, panes=[], age=3600.0)
    assert check(BOARD, TARGET) == ow.REASON_FRESH_GRACE


def test_a_pane_or_a_mature_directory_ends_the_grace(tmp_path):
    assert make_checker(tmp_path, panes=[pane(TARGET)],
                        age=3600.0)(BOARD, TARGET) is None
    assert make_checker(tmp_path, panes=[],
                        age=2 * 86_400.0)(BOARD, TARGET) is None


def test_unknown_age_never_skips(tmp_path):
    assert make_checker(tmp_path, panes=[],
                        age=None)(BOARD, TARGET) is None


def test_grace_knob_zero_disables_it(tmp_path):
    pdir = tmp_path / "profiles"
    (pdir / TARGET).mkdir(parents=True)
    check = ow.make_paneless_checker(
        profiles_dir=str(pdir), repl=FakeRepl(panes=[]),
        fresh_grace_s=0, _profile_age=lambda *a, **k: 0.0)
    assert check(BOARD, TARGET) is None


# ── 4. the consequence: DEFER, not drain (the card's pin) ────────────────────

def _run(tmp_path, state_path, monkeypatch, age=3600.0, fresh_grace_s=None):
    """run_tick at the W2 shape: no panes, fresh (or given-age) profile dir.

    ``profile_age_seconds`` is monkeypatched because the suite's clock is
    injected (NOW = 1.8e9 is days ahead of the real fixture directory): the
    age VERDICT is what these tests pin, and the real-directory path is
    covered by ``test_a_real_new_directory_reads_fresh``."""
    monkeypatch.setattr(ow, "profile_age_seconds",
                        lambda *a, **k: age)
    db = seeded(tmp_path, state_path)
    pdir = tmp_path / "profiles"
    (pdir / TARGET).mkdir(parents=True, exist_ok=True)
    (pdir / TARGET / "SOUL.md").write_text("orchestrator\n")
    paused = tmp_path / "kanban_paused.json"
    paused.write_text(json.dumps({}))
    repl = FakeRepl(panes=[])
    kw = {} if fresh_grace_s is None else {"fresh_grace_s": fresh_grace_s}
    dec = ow.run_tick(now=DELIVER, repl=repl, boards={BOARD: db},
                      profiles_dir=str(pdir), paused_path=str(paused),
                      audit_path=str(tmp_path / "audit.jsonl"),
                      state_path=state_path, **kw)
    return dec, repl, db


def test_fresh_board_defers_keeps_the_batch_and_writes_nothing(tmp_path,
                                                               state_path,
                                                               monkeypatch):
    """Card pin, end to end: a never-paned new board shows a BOUNDED/GRACED
    outcome in waker state — a named ``fresh-orch-grace`` record, the batch
    KEPT (deferred, not drained), zero injects, zero audit lines."""
    dec, repl, _db = _run(tmp_path, state_path, monkeypatch)
    assert dec == [] and repl.injects == []
    assert skip_rec(state_path)["reason"] == ow.REASON_FRESH_GRACE
    assert pending_n(state_path) == 1               # KEPT, not drained
    assert not os.path.exists(str(tmp_path / "audit.jsonl"))


def test_grace_knob_zero_restores_the_retry_path(tmp_path, state_path,
                                                 monkeypatch):
    """The disable path: fresh_grace_s=0 = pre-W2-4 behavior."""
    dec, repl, _db = _run(tmp_path, state_path, monkeypatch,
                          fresh_grace_s=0)
    assert len(dec) == 1 and dec[0]["ok"] is False   # attempted + audited
    assert skip_rec(state_path) is None


def test_grace_expiry_hands_the_board_back_to_normal_retry(tmp_path,
                                                           state_path,
                                                           monkeypatch):
    """BOUNDED: once the directory reads older than the grace window the
    board is owned by the ordinary retry path again — an attempt is made and
    audited, exactly the pre-W2-4 behavior."""
    monkeypatch.setattr(ow, "profile_age_seconds",
                        lambda *a, **k: 2 * 86_400.0)

    class FailRepl(FakeRepl):
        def inject(self, profile, text, mode="auto"):
            raise RuntimeError("no tmux pane running a Hermes REPL for "
                               f"profile '{profile}'")

    db = seeded(tmp_path, state_path)
    pdir = tmp_path / "profiles"
    (pdir / TARGET).mkdir(parents=True, exist_ok=True)
    (pdir / TARGET / "SOUL.md").write_text("orchestrator\n")
    paused = tmp_path / "kanban_paused.json"
    paused.write_text(json.dumps({}))
    audit = str(tmp_path / "audit.jsonl")
    ow.run_tick(now=DELIVER, repl=FailRepl(panes=[]), boards={BOARD: db},
                profiles_dir=str(pdir), paused_path=str(paused),
                audit_path=audit, state_path=state_path)
    with open(audit) as f:
        lines = [json.loads(x) for x in f if x.strip()]
    assert len(lines) == 1 and lines[0]["ok"] is False
    assert (ow.fail_state(ow.load_state(state_path)).get(BOARD) or {}).get("n") == 1
    assert skip_rec(state_path) is None             # grace record never armed


def test_status_surfaces_the_grace(tmp_path, state_path, monkeypatch):
    """The operator-visible half: the skip record renders through
    ``paneless_state`` with the stable reason token a doctor/verify row
    greps."""
    _run(tmp_path, state_path, monkeypatch)
    rec = skip_rec(state_path)
    assert rec["profile"] == TARGET
    assert rec["reason"] == "fresh-orch-grace"
    assert rec["n"] >= 1
