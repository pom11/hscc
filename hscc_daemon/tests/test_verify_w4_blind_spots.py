"""W4 verify blind spots (t_8da156b4) — four regression pins.

Each of today's 2026-12-15 misses gets a synthetic-gap RED and a healthy
GREEN: (1) an orch board with open cards whose waker target has no pane,
(2) a proxy watchdog at its replay cap with :4000 unbound, (3) a node being
healed 6x/hour (the .247 loop), (4) an installed release lagging trunk by N
merged commits (WARN, never a fail).
"""

import json
import sqlite3
import time

import pytest


def _raise(exc):
    raise exc


# ── 1. waker_panes ──────────────────────────────────────────────────────────


class TestCheckWakerPanes:
    def _run(self, boards, activity, resolve, panes, **kw):
        from hscc_daemon.verify import check_waker_panes
        kw.setdefault("config_fn", lambda: {"orch_map": {}, "skip_boards": []})
        kw.setdefault("paused_fn", lambda: set())
        return check_waker_panes(
            boards_fn=lambda: boards,
            activity_fn=lambda db, now, window: activity,
            resolve_fn=lambda board, orch_map=None: resolve(board),
            pane_fn=panes, **kw)

    def test_green_target_has_live_pane(self):
        r = self._run({"hscc": "db"}, {"open": 2, "recent": 0},
                      lambda b: "hscc-orch",
                      lambda: [{"profile": "hscc-orch"}])
        assert r["ok"] is True
        assert "1 board(s) needing a wake" in r["detail"]

    def test_red_board_with_no_pane_names_board_and_target(self):
        """Today's miss #1 verbatim: board 'orchpad' -> 'orchpad-orch', 0 panes."""
        r = self._run({"orchpad": "db"}, {"open": 3, "recent": 1},
                      lambda b: "orchpad-orch", lambda: [])
        assert r["ok"] is False
        assert "orchpad" in r["detail"]
        assert "orchpad-orch" in r["detail"]
        assert "0 live panes" in r["detail"]

    def test_red_no_resolvable_target_names_board(self):
        r = self._run({"kronos": "db"}, {"open": 1, "recent": 0},
                      lambda b: None, lambda: [])
        assert r["ok"] is False
        assert "kronos" in r["detail"]
        assert "NO resolvable orch target" in r["detail"]

    def test_recent_events_alone_require_a_pane(self):
        """All cards done but events moved < window ago still owe a wake."""
        r = self._run({"pontaje": "db"}, {"open": 0, "recent": 2},
                      lambda b: "pontaje-orch", lambda: [])
        assert r["ok"] is False
        assert "pontaje" in r["detail"]

    def test_idle_board_not_demanded(self):
        r = self._run({"old": "db"}, {"open": 0, "recent": 0},
                      lambda b: None, lambda: [])
        assert r["ok"] is True
        assert "0 board(s)" in r["detail"]

    def test_paused_and_skipped_boards_never_evaluated(self):
        from hscc_daemon.verify import check_waker_panes

        def _boom(db, now, window):
            raise AssertionError("paused board must not be read")

        def _no_panes():
            raise AssertionError("no board needs a pane sweep")

        r = check_waker_panes(
            boards_fn=lambda: {"a": "db", "b": "db"},
            activity_fn=_boom,
            pane_fn=_no_panes,
            config_fn=lambda: {"orch_map": {}, "skip_boards": ["a"]},
            paused_fn=lambda: {"b"})
        assert r["ok"] is True
        assert "2 paused/skipped" in r["detail"]

    def test_retired_profile_is_excused_not_green_silently(self):
        r = self._run({"sphoin": "db"}, {"open": 1, "recent": 0},
                      lambda b: "sphoin-orch", lambda: [],
                      exempt_fn=lambda board, target: "retired-orch-profile")
        assert r["ok"] is True
        assert "1 exempt" in r["detail"]

    def test_blind_pane_sweep_is_unverified_not_red_or_green(self):
        def _blind():
            raise RuntimeError("two tmux servers, refusing to guess")
        r = self._run({"hscc": "db"}, {"open": 1, "recent": 0},
                      lambda b: "hscc-orch", _blind)
        assert r["ok"] is None
        assert "unverified" in r["detail"]

    def test_unreadable_board_db_is_unverified_naming_board(self):
        from hscc_daemon.verify import check_waker_panes
        r = check_waker_panes(
            boards_fn=lambda: {"locked": "db"},
            activity_fn=lambda db, now, window: _raise(
                sqlite3.OperationalError("locked")),
            resolve_fn=lambda board, orch_map=None: "locked-orch",
            pane_fn=lambda: [],
            config_fn=lambda: {"orch_map": {}, "skip_boards": []},
            paused_fn=lambda: set())
        assert r["ok"] is None
        assert "locked" in r["detail"]

    def test_blind_enumeration_never_writes_the_home(self, monkeypatch,
                                                     tmp_path):
        """t_cc7b6023 posture: a failed LOOK by this row must not append a
        WARN to ~/.hscc/daemon.log. The waker keeps its own WARN via
        board_enumeration(); a pure observer renders, never logs."""
        from hscc_daemon import autodown
        from hscc_daemon.verify import check_waker_panes
        seen = {"ok": None, "reason": "", "warned": False}
        monkeypatch.setattr(autodown, "_KANBAN_LOAD", seen)
        monkeypatch.setenv("HERMES_AGENT_PATH",
                           str(tmp_path / "no-hermes-source"))
        logs = []
        monkeypatch.setattr(autodown, "log",
                            lambda *a, **k: logs.append(a))
        r = check_waker_panes()          # full default wiring, blind host
        assert r["ok"] is None
        assert "unverified" in r["detail"]
        assert logs == [], "observer wrote a log line on a blind look"
        assert seen["ok"] is False       # state memo still recorded

    def test_default_activity_counts_open_and_recent(self, tmp_path):
        """_waker_board_activity uses the ONE non-terminal predicate."""
        from hscc_daemon.verify import _waker_board_activity
        db = tmp_path / "kanban.db"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE tasks (id text, status text)")
        conn.execute("CREATE TABLE task_events (id integer primary key, "
                     "created_at real)")
        now = time.time()
        conn.executemany(
            "INSERT INTO tasks VALUES (?,?)",
            [("t1", "running"), ("t2", "done"), ("t3", "archived"),
             ("t4", "blocked"), ("t5", None)])
        conn.executemany(
            "INSERT INTO task_events (created_at) VALUES (?)",
            [(now - 60,), (now - 999999,)])
        conn.commit()
        conn.close()
        act = _waker_board_activity(str(db), now, 86400)
        assert act == {"open": 2, "recent": 1}   # running + NULL; fresh event


# ── 2. proxy_watchdog ───────────────────────────────────────────────────────


class TestCheckProxyWatchdog:
    def _run(self, state, bound, cap=96):
        from hscc_daemon.verify import check_proxy_watchdog
        return check_proxy_watchdog(
            state_read_fn=lambda name: state,
            bind_probe=lambda: bound, cap=cap)

    def test_healthy_streak_below_cap_port_bound(self, monkeypatch):
        monkeypatch.setattr("hscc_daemon.verify._intentional_window_verdict",
                            lambda: None, raising=False)
        monkeypatch.setattr("hscc_daemon.verify._stay_down_probe_verdict",
                            lambda w: None, raising=False)
        r = self._run({"relaunch_streak": 2}, True)
        assert r["ok"] is True
        assert "streak 2/96" in r["detail"]
        assert ":4000 bound" in r["detail"]

    def test_red_streak_at_cap_and_unbound(self, monkeypatch):
        """Today's miss #2: replay streak capped at 96 with :4000 dead."""
        monkeypatch.setattr("hscc_daemon.verify._intentional_window_verdict",
                            lambda: None, raising=False)
        monkeypatch.setattr("hscc_daemon.verify._stay_down_probe_verdict",
                            lambda w: None, raising=False)
        r = self._run({"relaunch_streak": 96, "last_error": "timed out"},
                      False)
        assert r["ok"] is False
        assert "96 at cap 96" in r["detail"]
        assert "STOPPED replaying" in r["detail"]
        assert "nothing listening on :4000" in r["detail"]

    def test_unbound_port_alone_is_red(self, monkeypatch):
        monkeypatch.setattr("hscc_daemon.verify._intentional_window_verdict",
                            lambda: None, raising=False)
        monkeypatch.setattr("hscc_daemon.verify._stay_down_probe_verdict",
                            lambda w: None, raising=False)
        r = self._run({"relaunch_streak": 0}, False)
        assert r["ok"] is False
        assert "nothing listening on :4000" in r["detail"]

    def test_next_step_names_where_the_replay_log_ACTUALLY_lives(
            self, monkeypatch):
        """AUDIT-proxy-watchdog F4: the replay log's writer is
        health._proxy_spawn_detached -> STATE_DIR/proxy-replay.log
        (~/.hscc/state/...), but this row's next_step named ~/.hscc/logs/...
        — a path measured NOT to exist — so an operator following it mid-
        :4000-outage was sent to a nonexistent file."""
        monkeypatch.setattr("hscc_daemon.verify._intentional_window_verdict",
                            lambda: None, raising=False)
        monkeypatch.setattr("hscc_daemon.verify._stay_down_probe_verdict",
                            lambda w: None, raising=False)
        r = self._run({"relaunch_streak": 0}, False)
        assert "~/.hscc/state/proxy-replay.log" in r["next_step"]
        assert "~/.hscc/logs/proxy-replay.log" not in r["next_step"]

    def test_garbage_streak_reads_as_at_cap(self, monkeypatch):
        monkeypatch.setattr("hscc_daemon.verify._intentional_window_verdict",
                            lambda: None, raising=False)
        monkeypatch.setattr("hscc_daemon.verify._stay_down_probe_verdict",
                            lambda w: None, raising=False)
        r = self._run({"relaunch_streak": "n/a"}, True)
        assert r["ok"] is False

    def test_missing_stream_row_is_unverified(self, monkeypatch):
        monkeypatch.setattr("hscc_daemon.verify._intentional_window_verdict",
                            lambda: None, raising=False)
        monkeypatch.setattr("hscc_daemon.verify._stay_down_probe_verdict",
                            lambda w: None, raising=False)
        r = self._run(None, True)
        assert r["ok"] is None
        assert "unverified" in r["detail"]

    def test_intentional_window_excuses_without_reading_state(
            self, monkeypatch):
        monkeypatch.setattr("hscc_daemon.verify._intentional_window_verdict",
                            lambda: "expected_down", raising=False)
        calls = []
        from hscc_daemon.verify import check_proxy_watchdog
        r = check_proxy_watchdog(
            state_read_fn=lambda name: calls.append(name) or {},
            bind_probe=lambda: True)
        assert r["ok"] is True
        assert "intentionally down by autodown" in r["detail"]
        assert calls == []   # excused BEFORE touching the supervisor state


# ── 3. drift_heal_loop ──────────────────────────────────────────────────────


class TestCheckDriftHealLoop:
    def _run(self, nodes, **kw):
        from hscc_daemon.verify import check_drift_heal_loop
        return check_drift_heal_loop(
            snapshot_fn=lambda now=None, window=None: {"nodes": nodes}, **kw)

    def test_green_quiet_ledger(self):
        r = self._run([])
        assert r["ok"] is True
        assert "no heal actions recorded" in r["detail"]

    def test_green_below_bound(self):
        r = self._run([{"node": "node-a", "strikes": 2}])
        assert r["ok"] is True
        assert "node(s) recorded" in r["detail"]

    def test_red_looping_node_named(self):
        """Today's miss #3: .247 recreated 6x/hour, invisible to the
        15-minute F5 breaker (1.5 strikes/window < 6 cap)."""
        r = self._run([{"node": "node-a", "strikes": 6}])
        assert r["ok"] is False
        assert "node-a: 6/h" in r["detail"]
        assert "above the bound of 3/h" in r["detail"]

    def test_bound_is_explicit_knob(self):
        r = self._run([{"node": "node-a", "strikes": 6}], bound=6)
        assert r["ok"] is True   # AT the bound is allowed; ABOVE is not
        r2 = self._run([{"node": "node-a", "strikes": 7}], bound=6)
        assert r2["ok"] is False

    def test_snapshot_failure_is_unverified(self):
        from hscc_daemon.verify import check_drift_heal_loop
        def _boom(now=None, window=None):
            raise OSError("unreadable")
        r = check_drift_heal_loop(snapshot_fn=_boom)
        assert r["ok"] is None
        assert "unverified" in r["detail"]

    def test_window_is_one_hour(self):
        from hscc_daemon.verify import check_drift_heal_loop
        seen = {}
        def _snap(now=None, window=None):
            seen["window"] = window
            return {"nodes": []}
        check_drift_heal_loop(snapshot_fn=_snap)
        assert seen["window"] == 3600.0


# ── 4. unreleased_commits ───────────────────────────────────────────────────


class TestCheckUnreleasedCommits:
    def _repo(self, tmp_path):
        (tmp_path / ".git").mkdir()
        return str(tmp_path)

    def test_warn_names_count_range_and_version(self, tmp_path):
        """Today's miss #4: 16 merged-but-unreleased commits, silent."""
        from hscc_daemon.verify import check_unreleased_commits
        r = check_unreleased_commits(
            repo_root=self._repo(tmp_path), installed_version="2.20.0",
            git_run=lambda argv, timeout: (0, "16\n"))
        assert r["ok"] is True             # WARN, never a FAIL
        assert "WARN" in r["detail"]
        assert "16 merged-but-unreleased" in r["detail"]
        assert "v2.20.0..origin/main" in r["detail"]

    def test_zero_count_green(self, tmp_path):
        from hscc_daemon.verify import check_unreleased_commits
        r = check_unreleased_commits(
            repo_root=self._repo(tmp_path), installed_version="2.20.0",
            git_run=lambda argv, timeout: (0, "0\n"))
        assert r["ok"] is True
        assert "WARN" not in r["detail"]

    def test_git_failure_is_unverified(self, tmp_path):
        from hscc_daemon.verify import check_unreleased_commits
        r = check_unreleased_commits(
            repo_root=self._repo(tmp_path), installed_version="2.20.0",
            git_run=lambda argv, timeout:
            (128, "fatal: ambiguous argument 'v9.9.9..origin/main'"))
        assert r["ok"] is None
        assert "unverified" in r["detail"]

    def test_not_a_repo_is_unverified(self, tmp_path):
        from hscc_daemon.verify import check_unreleased_commits
        r = check_unreleased_commits(
            repo_root=str(tmp_path / "nowhere"),
            installed_version="2.20.0",
            git_run=lambda argv, timeout: pytest.fail("must not run git"))
        assert r["ok"] is None
        assert "not a git checkout" in r["detail"]

    def test_range_is_tag_against_origin_main(self, tmp_path):
        """The argv itself is pinned: never a fetch, never a bare 'main'."""
        from hscc_daemon.verify import check_unreleased_commits
        seen = {}
        def _spy(argv, timeout):
            seen["argv"] = argv
            return 0, "3\n"
        check_unreleased_commits(
            repo_root=self._repo(tmp_path), installed_version="2.21.0",
            git_run=_spy)
        assert seen["argv"][-1] == "v2.21.0..origin/main"
        assert "fetch" not in seen["argv"]


# ── run_all integration ─────────────────────────────────────────────────────


def test_four_new_rows_join_run_all():
    from hscc_daemon.verify import run_all
    import inspect
    src = inspect.getsource(run_all)
    for fn in ("check_waker_panes", "check_proxy_watchdog",
               "check_drift_heal_loop", "check_unreleased_commits"):
        assert fn in src, f"{fn} not registered in run_all"
