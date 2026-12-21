"""The memori doctor row (MT-5, card t_b4d646e7).

Feature-side leg: every posture is pinned against artefacts the pipeline's
OWN writers produce — a memori_byodb.json in the shape
``MemoriBYODBMProvider.save_config`` writes, a ``memori_entity_fact`` table
with the SDK's local-stamp ``date_created``, ``agent.log`` lines in the
gateway's real ``%Y-%m-%d %H:%M:%S,%f LEVEL <logger>: msg`` format carrying
the ``local_augmentation`` logger tail, and 1.0.2-shaped ``messages`` rows
(epoch-real ``timestamp``, marker-prefixed ``api_content``).

The card's live-DB rule (state.db reads READ-ONLY) is pinned two ways: no
call reaches a real home inside a suite (the ``root=`` fence), and a
fixture's directory listing is identical before and after a full
``doctor_check`` — a row that is a read leaves nothing behind.

sys.path hygiene (reviewer-measured TEST-GOTCHA): nothing here adds a
plugins tree (or any directory containing a regular ``google`` package) to
sys.path — ``~/.hermes/plugins/google`` shadows ``google.protobuf``. Only
the bootstrap dir (conftest) and the repo-root-relative SOURCE files are
touched, the latter read as text, never imported.
"""

import datetime as dt
import json
import sqlite3
from pathlib import Path

import doctor_memori as dm

REPO_ROOT = Path(__file__).resolve().parents[2]

NOW = dt.datetime(2026, 12, 21, 12, 0, 0).timestamp()
WINDOW_S = 24 * 3600.0


def _ts(epoch):
    return dt.datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M:%S,000")


def _fact_stamp(epoch):
    return dt.datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M:%S")


def _make_store(path, facts_epochs):
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE memori_entity_fact "
                 "(id INTEGER PRIMARY KEY, content TEXT, date_created TEXT)")
    for epoch in facts_epochs:
        conn.execute(
            "INSERT INTO memori_entity_fact (content, date_created) "
            "VALUES ('a fact', ?)", (_fact_stamp(epoch),))
    conn.commit()
    conn.close()


def _make_state_db(path, turns):
    """``turns``: [(epoch, has_marker)] — user messages only."""
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE messages "
                 "(id INTEGER PRIMARY KEY, role TEXT, timestamp REAL, "
                 "api_content TEXT)")
    for epoch, marked in turns:
        content = (dm.PREFETCH_MARKER_PREFIX + " — entries follow.\n- a fact"
                   if marked else "plain user turn")
        conn.execute("INSERT INTO messages (role, timestamp, api_content) "
                     "VALUES ('user', ?, ?)", (epoch, content))
    conn.commit()
    conn.close()


def _augment_line(epoch, level, msg):
    return (f"{_ts(epoch)} INFO _hermes_user_memory."
            f"memori_byodb__source_50a8f350b55c14eb.local_augmentation: "
            f"{msg}\n")


def _home(tmp_path, *, configured=True, facts=(NOW - 3600,),
          logs=(), state_dbs=None):
    """A tmp hermes home in the shape the real writers leave behind."""
    home = tmp_path / "hermes"
    (home / "logs").mkdir(parents=True)
    if configured:
        (home / "memori_byodb.json").write_text(
            json.dumps({"entity_id": "operator", "db_path":
                        str(home / "memori_byodb.db")}), encoding="utf-8")
        _make_store(home / "memori_byodb.db", facts)
    lines = []
    for epoch, kind in logs:
        if kind == "ok":
            lines.append(_augment_line(epoch, "INFO",
                                       dm.AUGMENT_OK + "11 facts"))
        elif kind == "no_list":
            lines.append(_augment_line(epoch, "WARNING",
                                       dm.AUGMENT_NO_LIST + ": nope"))
        elif kind == "failed":
            lines.append(_augment_line(
                epoch, "ERROR", "Local LLM augmentation failed: boom"))
    if lines:
        (home / "logs" / "agent.log").write_text("".join(lines),
                                                 encoding="utf-8")
    if state_dbs is None:
        state_dbs = {"": [(NOW - 3600, True), (NOW - 3500, True),
                          (NOW - 3400, False), (NOW - 3300, True)]}
    for rel, turns in state_dbs.items():
        if rel:
            (home / rel).parent.mkdir(parents=True, exist_ok=True)
            _make_state_db(home / rel, turns)
        else:
            _make_state_db(home / "state.db", turns)
    return home


def _check(home, **kw):
    return dm.doctor_check(root=str(home), now=NOW, **kw)


# ── clean posture ──────────────────────────────────────────────────────────

def test_clean_home_is_green_with_counts(tmp_path):
    home = _home(tmp_path)
    res = _check(home)
    assert res["ok"] is True, res["detail"]
    assert res["fatal"] is False
    assert "3/4 turns" in res["detail"] and "75%" in res["detail"]
    assert res["detail"].count("1 fact(s) written") == 1


def test_registry_seam_routes_the_injected_verdict(tmp_path):
    """The bootstrap-side routing: build_row with the seam hands through the
    injected verdict, five fields, for the row's registry entry."""
    import doctor
    import doctor_rows
    spec = next(s for s in doctor.FEATURE_CHECK_ROWS if s.key == "memori")
    assert spec.row_kwargs == ("hermes_home",), \
        "the memori row takes hermes_home only (no hscc_dir: it reads no ~/.hscc)"
    seam = lambda: {"name": dm.CHECK_NAME, "ok": False, "fatal": False,  # noqa: E731
                    "detail": "seam-verdict", "fix": "seam-fix"}
    row = doctor_rows.build_row(doctor, spec, seam,
                                hermes_home=str(tmp_path / ".hermes"))
    assert row.name == dm.CHECK_NAME
    assert row.ok is False and row.fatal is False
    assert row.detail == "seam-verdict"


def test_registry_refusal_is_an_error_never_a_quiet_row():
    """Under pytest without a seam the generic path renders the module's own
    refusal (an ERROR naming the seam) — the never-silent-OK rule at the
    wiring level."""
    import doctor
    import doctor_rows
    spec = next(s for s in doctor.FEATURE_CHECK_ROWS if s.key == "memori")
    row = doctor_rows.build_row(doctor, spec, None, hermes_home="/nonexistent")
    assert row.ok is False
    assert "refused" in row.detail and "_memori_check" in row.detail


# ── every threshold missed is NAMED ────────────────────────────────────────

def test_zero_facts_with_turns_names_capture_stall(tmp_path):
    home = _home(tmp_path, facts=())
    res = _check(home)
    assert res["ok"] is False
    assert "memori capture stalled" in res["detail"]
    assert "0 fact(s) written" in res["detail"]


def test_failed_augmentation_names_count_and_sample(tmp_path):
    home = _home(tmp_path, logs=[(NOW - 100, "failed"), (NOW - 50, "ok")])
    res = _check(home)
    assert res["ok"] is False
    assert "augmentation failures: 1 failed run(s)" in res["detail"]
    assert "boom" in res["detail"]          # newest failed line, named
    assert "ok=1" in res["detail"]


def test_no_list_runs_are_counted_but_not_a_fault(tmp_path):
    home = _home(tmp_path, logs=[(NOW - 100, "no_list"),
                                 (NOW - 90, "no_list"),
                                 (NOW - 80, "ok")])
    res = _check(home)
    assert res["ok"] is True, res["detail"]
    assert "no-list=2" in res["detail"]     # reported, not claimed


def test_low_hit_rate_names_both_sides_of_the_fraction(tmp_path):
    home = _home(tmp_path, state_dbs={"": [(NOW - 100, True)] +
                                      [(NOW - 90 - i, False)
                                       for i in range(4)]})
    res = _check(home)
    assert res["ok"] is False
    assert "prefetch hit-rate low" in res["detail"]
    assert "1/5 turns" in res["detail"] and "20%" in res["detail"]
    assert "50%" in res["detail"]           # the threshold it missed


def test_zero_turns_is_unchecked_not_a_clean_rate(tmp_path):
    home = _home(tmp_path, state_dbs={"": []})
    res = _check(home)
    assert res["ok"] is False
    assert "prefetch UNCHECKED" in res["detail"]
    assert "not a clean hit-rate" in res["detail"]


def test_unreadable_state_db_is_named_and_partial(tmp_path):
    home = _home(tmp_path)
    (home / "profiles").mkdir()
    (home / "profiles" / "broken").mkdir()
    (home / "profiles" / "broken" / "state.db").write_bytes(b"not a db")
    res = _check(home)
    assert res["ok"] is False
    assert "state.db unreadable" in res["detail"]
    assert "PARTIAL" in res["detail"]


def test_unreadable_fact_store_never_counts_as_zero(tmp_path):
    home = _home(tmp_path)
    (home / "memori_byodb.db").write_bytes(b"not a db")
    res = _check(home)
    assert res["ok"] is False
    assert "memori store unreadable" in res["detail"]
    assert "UNCHECKED" in res["detail"]


def test_not_configured_is_a_clean_noop(tmp_path):
    home = _home(tmp_path, configured=False)
    res = _check(home)
    assert res["ok"] is True               # nothing installed, nothing to audit
    assert "not configured" in res["detail"]


# ── windowing: 24h means 24h ───────────────────────────────────────────────

def test_stale_facts_and_turns_do_not_count(tmp_path):
    old = NOW - 25 * 3600.0
    home = _home(tmp_path, facts=(old,), logs=[(old, "ok")],
                 state_dbs={"": [(old, True), (old, True)]})
    res = _check(home)
    assert res["ok"] is False
    assert "capture stalled" in res["detail"]
    assert "prefetch UNCHECKED" in res["detail"]
    assert "ok=0" in res["detail"]         # the stale log line stayed stale


def test_rotated_log_lines_in_window_are_counted(tmp_path):
    home = _home(tmp_path, logs=[(NOW - 100, "failed")])
    (home / "logs" / "agent.log.1").write_text(
        _augment_line(NOW - 200, "INFO",
                      "Local augmentation extracted 4 facts"),
        encoding="utf-8")
    res = _check(home)
    assert "failed=1" in res["detail"] and "ok=1" in res["detail"]


def test_augmentation_lines_from_other_loggers_are_ignored(tmp_path):
    home = _home(tmp_path)
    (home / "logs" / "agent.log").write_text(
        f"{_ts(NOW - 60)} INFO some.other.logger: Local augmentation "
        "extracted 99 facts (quoted in an agent echo)\n", encoding="utf-8")
    tally = dm.scan_augmentation_logs(home / "logs", NOW - WINDOW_S)
    assert tally == {"ok": 0, "no_list": 0, "failed": 0, "unreadable": 0,
                     "sample_failed": ""}


# ── enumeration rules ──────────────────────────────────────────────────────

def test_dot_dirs_are_not_profiles(tmp_path):
    """A recycle-style ``profiles/.deleted`` tree must not add phantom
    turns (fleet rule: enumerate non-dot dirs only)."""
    home = _home(tmp_path, state_dbs={})
    _make_state_db(home / "state.db", [(NOW - 60, True)])
    recycle = home / "profiles" / ".deleted"
    recycle.mkdir(parents=True)
    _make_state_db(recycle / "state.db", [(NOW - 60, False)] * 5)
    paths = dm.state_db_paths(home)
    assert paths == [str(home / "state.db")]


def test_profile_state_dbs_join_the_denominator(tmp_path):
    home = _home(tmp_path, state_dbs={})
    _make_state_db(home / "state.db", [(NOW - 60, True), (NOW - 50, False)])
    (home / "profiles" / "backend-engineer").mkdir(parents=True)
    _make_state_db(home / "profiles" / "backend-engineer" / "state.db",
                   [(NOW - 40, True), (NOW - 30, False)])
    tally = dm.scan_prefetch_hits(dm.state_db_paths(home),
                                  NOW - WINDOW_S,
                                  dm.PREFETCH_MARKER_PREFIX)
    assert tally["turns"] == 4 and tally["hits"] == 2


def test_pre_marker_schema_is_skipped_not_a_fault(tmp_path):
    home = _home(tmp_path, state_dbs={})
    db = home / "state.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, role TEXT, "
                 "timestamp REAL)")   # no api_content: pre-1.0.2
    conn.execute("INSERT INTO messages (role, timestamp) "
                 "VALUES ('user', ?)", (NOW,))
    conn.commit()
    conn.close()
    tally = dm.scan_prefetch_hits(dm.state_db_paths(home), NOW - WINDOW_S,
                                  dm.PREFETCH_MARKER_PREFIX)
    assert tally == {"turns": 0, "hits": 0, "unreadable": [],
                     "skipped_schema": 1}


# ── thresholds ─────────────────────────────────────────────────────────────

def test_threshold_overrides_move_the_verdict(tmp_path):
    home = _home(tmp_path, state_dbs={"": [(NOW - 100, True)] +
                                      [(NOW - 90 - i, False)
                                       for i in range(4)]})
    assert _check(home)["ok"] is False                      # 20% < 50%
    res = _check(home, thresholds={"min_prefetch_hit_rate": 0.2})
    assert res["ok"] is True, res["detail"]                 # 20% >= 20%


def test_garbage_threshold_keys_cannot_reach_the_verdict():
    got = dm.resolve_thresholds({"min_facts_per_window": -5,
                                 "unknown_knob": 99,
                                 "max_augment_failed": True,
                                 "window_hours": "24"})
    assert got == dm.THRESHOLD_DEFAULTS


# ── the fence and the read-only rule ───────────────────────────────────────

def test_fence_refuses_a_live_read_inside_a_suite(monkeypatch):
    res = dm.doctor_check()                     # root absent, under pytest
    assert res["ok"] is False
    assert "refused" in res["detail"] and "_memori_check" in res["detail"]


def test_the_row_writes_nothing_next_to_what_it_reads(tmp_path):
    home = _home(tmp_path, logs=[(NOW - 60, "ok")])
    before = sorted(str(p.relative_to(home)) for p in home.rglob("*"))
    _check(home)
    after = sorted(str(p.relative_to(home)) for p in home.rglob("*"))
    assert before == after
    # ...and the fact store stays untouched: a read-only URI never produces
    # -wal/-journal siblings even when a foreign writer left one behind.
    assert not any(p.endswith(("-wal", "-shm", "-journal")) for p in after)


# ── drift pins (source-grep: the emitting modules are never imported) ─────

def _source(relpath):
    return (REPO_ROOT / relpath).read_text(encoding="utf-8")


def test_markers_stay_true_to_the_emitting_modules():
    init_src = _source("memori_byodb/__init__.py")
    aug_src = _source("memori_byodb/local_augmentation.py")
    assert 'PREFETCH_MARKER = (\n    "Memori BYODB auto-recall' in init_src
    assert init_src.count(dm.PREFETCH_MARKER_PREFIX) >= 1
    assert dm.AUGMENT_OK in aug_src
    assert dm.AUGMENT_NO_LIST in aug_src
    for marker in dm.AUGMENT_FAILED:
        assert marker in aug_src


def test_doctor_fallback_name_equals_the_module_check_name():
    import doctor
    assert doctor._MEMORI_CHECK_NAME == dm.CHECK_NAME
