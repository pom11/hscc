"""``queue_landed`` is a wake kind: a landing must reach the live orch pane.

Regression pin for t_afcf8501 (no orch wake on merge-queue landings). The
emit side is pinned in ``test_merge_queue_landing_wake.py``; this file pins
the CONSUMER: a ``queue_landed`` row is scanned, described with the PR
number + short SHA, and delivered on the waker's single inject channel —
and, being outside ``GATEWAY_WAKE_KINDS``, it is never asked about the
wake-claim dedupe nor suppressed by a gateway cursor that ran ahead.

Three-tick law (see test_orch_waker_dedupe): the first tick of a board only
tail-starts the watermark, the second batches the event, the third — past
the 90 s debounce — delivers.
"""

import sqlite3

from hscc_daemon import orch_waker as ow

NOW = 1_800_000_000
BOARD = "hscc"
ORCH = "hscc-orch"
TASK = "t_afcf8501"
SHA = "deadbeefcafebabe"

SCHEMA = """
CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT);
CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT,
  run_id INTEGER, kind TEXT, payload TEXT, created_at INTEGER);
CREATE TABLE kanban_notify_subs (
    task_id       TEXT NOT NULL,
    platform      TEXT NOT NULL,
    chat_id       TEXT NOT NULL,
    thread_id     TEXT NOT NULL DEFAULT '',
    user_id       TEXT,
    user_id_alt   TEXT,
    chat_type     TEXT,
    notifier_profile TEXT,
    delivery_mode TEXT NOT NULL DEFAULT 'notify',
    delivery_metadata TEXT,
    created_at    INTEGER NOT NULL,
    last_event_id INTEGER NOT NULL DEFAULT 0,
    last_ping_event_id INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (task_id, platform, chat_id, thread_id));
"""


def make_board(tmp_path):
    path = str(tmp_path / "kanban.db")
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.execute("INSERT INTO tasks VALUES (?, ?)",
                 (TASK, "ORCH-WAKE-ON-QUEUE-LANDINGS: wake the pane"))
    conn.commit()
    conn.close()
    return path


def add_event(db, event_id=None, kind="queue_landed",
              payload='{"pr": 7, "sha": "%s", "via": "hscc merge-queue"}' % SHA,
              run_id=None):
    conn = sqlite3.connect(str(db))
    if event_id is None:
        conn.execute(
            "INSERT INTO task_events (task_id, run_id, kind, payload, "
            "created_at) VALUES (?, ?, ?, ?, ?)",
            (TASK, run_id, kind, payload, NOW))
    else:
        conn.execute(
            "INSERT INTO task_events (id, task_id, run_id, kind, payload, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (event_id, TASK, run_id, kind, payload, NOW))
    conn.commit()
    conn.close()


def add_sub_ahead(db, event_id):
    """A gateway subscription whose cursor has run PAST our event —
    the state that suppresses every GATEWAY_WAKE_KINDS event."""
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO kanban_notify_subs (task_id, platform, chat_id, "
        "notifier_profile, delivery_mode, created_at, last_event_id) "
        "VALUES (?, 'local', ?, ?, 'notify+wake', ?, ?)",
        (TASK, f"local-{ORCH}", ORCH, NOW - 1000, event_id))
    conn.commit()
    conn.close()


class Inject:
    def __init__(self):
        self.calls = []

    def __call__(self, board, text):
        self.calls.append((board, text))


def _tick(now, db, state_path, inject=None):
    kw = {} if inject is None else {"inject": inject}
    return ow.tick(now=now, boards={BOARD: db}, state_path=str(state_path),
                   has_orch=lambda b: ORCH, **kw)


def _deliver_after_landing(db, tmp_path, inject):
    """Land an event between ticks; return the third tick's decisions."""
    _tick(NOW - 1, db, tmp_path)            # tail-start: watermark only
    add_event(db)
    _tick(NOW, db, tmp_path)                # batch (debounce: cannot speak)
    return _tick(NOW + 95, db, tmp_path, inject=inject)


def test_queue_landed_wakes_with_pr_and_sha(tmp_path):
    db = make_board(tmp_path)
    state = tmp_path / "state.json"
    inject = Inject()
    dec = _deliver_after_landing(db, state, inject)
    assert len(dec) == 1
    assert dec[0]["lines"] == [
        f"{TASK} queue landed PR #7 @deadbeef — "
        "ORCH-WAKE-ON-QUEUE-LANDINGS: wake the pane"]
    # Delivered once, on the waker's single channel (inject is
    # ``(board, msg)``, per make_inject).
    assert len(inject.calls) == 1
    board, text = inject.calls[0]
    assert board == BOARD
    assert "PR #7" in text and "@deadbeef" in text


def test_queue_landed_malformed_payload_still_wakes():
    row = (1, TASK, None, "queue_landed", "{not json", NOW, "T")
    assert ow.describe(row) == f"{TASK} queue landed — T"


def test_ahead_gateway_cursor_never_suppresses_the_landing(tmp_path):
    """``queue_landed`` sits OUTSIDE GATEWAY_WAKE_KINDS, so the gateway
    stopgap (and the wake-claim dedupe) must not silence it — a
    notify+wake sub that already consumed past the row is a STATE of the
    other channel, not a claim on ours. Suppressing here would re-create
    the silent-landing defect from the other side."""
    db = make_board(tmp_path)
    state = tmp_path / "state.json"
    _tick(NOW - 1, db, state)
    # The landing row will be id 1; push a sub cursor to 5 (past it).
    add_sub_ahead(db, 5)
    add_event(db)                            # id 1
    _tick(NOW, db, state)
    inject = Inject()
    dec = _tick(NOW + 95, db, state, inject=inject)
    assert len(dec) == 1, dec
    assert len(inject.calls) == 1


def test_queue_landed_is_never_claimable():
    """The dedupe table keys claims to GATEWAY_WAKE_KINDS; a landing kind
    entering it would mean the gateway owes a wake it cannot take."""
    assert "queue_landed" in ow.KINDS
    assert "queue_landed" not in ow.GATEWAY_WAKE_KINDS
