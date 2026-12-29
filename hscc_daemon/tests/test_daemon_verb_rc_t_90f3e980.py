"""Audit findings 11 + 13 (card t_90f3e980) — a printed error must EXIT nonzero.

FINDING 11: main() called the daemon verbs without ``sys.exit``, so whatever a
verb printed, the process said 0. ``hscc stop`` that failed, a ``hscc start``
refused by the single-instance lock — every script/chainer downstream saw
success. ``check`` and ``notify`` already propagate rc; the rest join them.

FINDING 13 (daemon half): ``stats`` / ``throughput`` / ``autoscale`` /
``escalate`` called ``sys.exit(0)`` UNCONDITIONALLY — "nothing collected" was
green to automation.

What is NOT changed and is pinned so here deliberately, because bootstrap and
restart_daemon.sh lean on it: an idempotent end-state is success.
``start`` when the daemon already runs, and ``stop`` when nothing runs, stay
0 — only a REFUSED or FAILED verb turns red.

Nothing in this file forks, signals a real pid, or touches the daemon: every
seam (get_pid, os.fork, os.kill, _read_start_verdict, compute_*, scan) is
patched before the verb runs.
"""

import io
import sys
from contextlib import redirect_stdout

import pytest

from hscc_daemon import cli, daemon_ops, hscc as hscc_mod


# ── finding 11: cmd_start / cmd_stop return codes ──────────────────────────

def test_start_refused_returns_1(monkeypatch):
    """The single-instance lock refuses the start: the parent branch must
    return 1, not print an error panel and return None."""
    monkeypatch.setattr(daemon_ops, "get_pid", lambda: None)
    monkeypatch.setattr(cli.os, "fork", lambda: 4242)  # parent branch
    monkeypatch.setattr(cli, "_read_start_verdict",
                        lambda *_a: "refused\texisting daemon loop holds the lock")

    rc = cli.cmd_start()
    assert rc == 1, "a refused start printed an error and must exit nonzero"


def test_start_already_running_stays_0(monkeypatch):
    """Bootstrap idempotence: 'already running' is the desired end state —
    it warns, it does not fail. An install must not stop because of this."""
    monkeypatch.setattr(daemon_ops, "get_pid", lambda: 999999)
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig=0: None)  # alive

    rc = cli.cmd_start()
    assert rc == 0


def test_stop_failure_returns_1(monkeypatch):
    """A kill that raises (EPERM etc.) is a FAILED stop: rc 1."""
    monkeypatch.setattr(daemon_ops, "get_pid", lambda: 999999)

    def _raise(pid, sig):
        raise PermissionError("Operation not permitted")

    monkeypatch.setattr(cli.os, "kill", _raise)

    rc = cli.cmd_stop()
    assert rc == 1, "a failed stop printed an error and must exit nonzero"


def test_stop_not_running_stays_0(monkeypatch):
    """Stopping a daemon that is not running is the end state requested —
    0, every restart script in the tree relies on it."""
    monkeypatch.setattr(daemon_ops, "get_pid", lambda: None)
    monkeypatch.setattr(daemon_ops, "write_stopped", lambda: None)

    rc = cli.cmd_stop()
    assert rc == 0


# ── finding 11: main() propagates the rc ──────────────────────────────────

def test_main_stop_propagates_rc_1(monkeypatch):
    import types
    fake = types.SimpleNamespace(
        cmd_start=lambda: 0, cmd_stop=lambda: 1, cmd_status=lambda: 0,
        cmd_watch=lambda s=None: 0, cmd_triggers=lambda: 0,
        cmd_log=lambda: 0, cmd_heal=lambda **k: 0,
        cmd_start_daemon=lambda: 0)
    monkeypatch.setitem(sys.modules, "hscc_daemon.cli", fake)
    fake_plist = types.SimpleNamespace(cmd_plist=lambda: 0,
                                       cmd_install=lambda: 0,
                                       cmd_uninstall=lambda: 0)
    monkeypatch.setitem(sys.modules, "hscc_daemon.install", fake_plist)
    monkeypatch.setattr(sys, "argv", ["hscc", "stop"])

    with pytest.raises(SystemExit) as exc:
        hscc_mod.main()
    assert exc.value.code == 1


def test_main_start_propagates_rc_0_on_ok(monkeypatch):
    import types
    fake = types.SimpleNamespace(
        cmd_start=lambda: 0, cmd_stop=lambda: 0, cmd_status=lambda: 0,
        cmd_watch=lambda s=None: 0, cmd_triggers=lambda: 0,
        cmd_log=lambda: 0, cmd_heal=lambda **k: 0,
        cmd_start_daemon=lambda: 0)
    monkeypatch.setitem(sys.modules, "hscc_daemon.cli", fake)
    monkeypatch.setattr(sys, "argv", ["hscc", "start"])

    with pytest.raises(SystemExit) as exc:
        hscc_mod.main()
    assert exc.value.code == 0


# ── finding 13: nothing-collected is not green ─────────────────────────────

def test_throughput_zero_nodes_exits_1(monkeypatch):
    from hscc_daemon import throughput as tp_mod
    monkeypatch.setattr(sys, "argv", ["hscc", "throughput"])
    monkeypatch.setattr(tp_mod, "compute_throughput", lambda: {
        "by_node": {},
        "fleet": {"nodes_ok": 0, "nodes_total": 3, "prompt_tokens": 0,
                  "generation_tokens": 0, "running": 0, "waiting": 0},
    })
    out = io.StringIO()
    with redirect_stdout(out), pytest.raises(SystemExit) as exc:
        hscc_mod._handle_throughput()
    assert exc.value.code == 1, \
        "0 of 3 nodes answering is a failed read, not a green empty table"


def test_throughput_healthy_exits_0(monkeypatch):
    from hscc_daemon import throughput as tp_mod
    monkeypatch.setattr(sys, "argv", ["hscc", "throughput", "--json"])
    monkeypatch.setattr(tp_mod, "compute_throughput", lambda: {
        "by_node": {"http://192.0.2.10:8000/metrics": {"prompt_tokens": 5}},
        "fleet": {"nodes_ok": 1, "nodes_total": 1},
    })
    out = io.StringIO()
    with redirect_stdout(out), pytest.raises(SystemExit) as exc:
        hscc_mod._handle_throughput()
    assert exc.value.code == 0


def test_autoscale_zero_nodes_exits_1(monkeypatch):
    from hscc_daemon import throughput as tp_mod
    from hscc_daemon import autoscale as as_mod
    monkeypatch.setattr(sys, "argv", ["hscc", "autoscale"])
    monkeypatch.setattr(tp_mod, "compute_throughput", lambda: {
        "by_node": {},
        "fleet": {"nodes_ok": 0, "nodes_total": 2},
    })
    monkeypatch.setattr(as_mod, "decide_scale",
                        lambda tp, current_workers: {"action": "none",
                                                     "reason": "no data"})
    out = io.StringIO()
    with redirect_stdout(out), pytest.raises(SystemExit) as exc:
        hscc_mod._handle_autoscale()
    assert exc.value.code == 1


def test_stats_no_activity_log_exits_1(monkeypatch, tmp_path):
    from hscc_daemon import stats as stats_mod
    monkeypatch.setattr(stats_mod.os.path, "expanduser",
                        lambda p: str(tmp_path) + "/.hscc" if p == "~/.hscc" else p)
    monkeypatch.setattr(stats_mod, "compute_stats",
                        lambda since_days=7: {"since_days": since_days,
                                              "completions": {"total": 0},
                                              "activity": {}})
    monkeypatch.setattr(sys, "argv", ["hscc", "stats"])
    out = io.StringIO()
    with redirect_stdout(out), pytest.raises(SystemExit) as exc:
        hscc_mod._handle_stats()
    assert exc.value.code == 1, \
        "neither task_completions.jsonl nor tool_events.jsonl exists — nothing was collected"


def test_stats_with_activity_log_exits_0(monkeypatch, tmp_path):
    from hscc_daemon import stats as stats_mod
    home = tmp_path / ".hscc"
    (home).mkdir()
    (home / "task_completions.jsonl").write_text("")
    monkeypatch.setattr(stats_mod.os.path, "expanduser",
                        lambda p: str(home) if p == "~/.hscc" else p)
    monkeypatch.setattr(stats_mod, "compute_stats",
                        lambda since_days=7: {"since_days": since_days,
                                              "completions": {"total": 0},
                                              "activity": {}})
    monkeypatch.setattr(sys, "argv", ["hscc", "stats"])
    out = io.StringIO()
    with redirect_stdout(out), pytest.raises(SystemExit) as exc:
        hscc_mod._handle_stats()
    assert exc.value.code == 0


def test_escalate_db_unreachable_exits_1(monkeypatch):
    """An EMPTY list from a DB-unreachable scan is not 'none pending' — the
    watcher now reports the swallow through the additive _failure_out seam."""
    from hscc_daemon import escalate_watcher as ew_mod
    monkeypatch.setattr(sys, "argv", ["hscc", "escalate"])

    def _scan(*, _reassign=None, _notify=None, _failure_out=None, **kw):
        if _failure_out is not None:
            _failure_out.append("kanban db unreachable")
        return []

    monkeypatch.setattr(ew_mod, "scan_and_escalate", _scan)
    out = io.StringIO()
    with redirect_stdout(out), pytest.raises(SystemExit) as exc:
        hscc_mod._handle_escalate()
    assert exc.value.code == 1


def test_escalate_clean_empty_exits_0(monkeypatch):
    from hscc_daemon import escalate_watcher as ew_mod
    monkeypatch.setattr(sys, "argv", ["hscc", "escalate"])
    monkeypatch.setattr(ew_mod, "scan_and_escalate",
                        lambda **kw: [])
    out = io.StringIO()
    with redirect_stdout(out), pytest.raises(SystemExit) as exc:
        hscc_mod._handle_escalate()
    assert exc.value.code == 0
