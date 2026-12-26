"""Leg-shape fd-hygiene law: the rotating-logger registry must not keep an
fd per test (card t_6877cf3e, from fd-audit t_f6db88e9).

fd-audit t_f6db88e9 measured the full ``hscc_daemon`` leg at f082d8827c:
baseline 12 fds at session start -> 251 at session end, 234 of which are
``_GzipRotatingFileHandler`` streams on per-test tmp dirs, one fd per
distinct test tmp path, never freed (``daemon_ops._handlers`` has no
eviction; ``logging.getLogger("hscc_daemon.rotating." + path)`` double-pins
each one in the global ``loggerDict``).

This test reproduces the leg shape IN-PROCESS: ~30 sequential mini-cases,
each writing one line to a unique tmp-dir log path exactly like a test does.
Without the conftest purge fixture each param leaks +1 fd and the delta
grows to ~+29 (RED). With it, every param's handler is closed at teardown
and the delta stays < 5 (GREEN).

The samples are taken while each param's own handler is still open, so the
assertion compares like-for-like steady states, not transients.
"""

import os

import pytest

from hscc_daemon import daemon_ops

#: fds open right after each param's log write (module-level: the 30 params
#: share one process, exactly like the 30 real tests of the leg do).
_SAMPLES = []


def _open_fd_count():
    """fds open in THIS process (per-process fdesc view on macOS and Linux)."""
    return len(os.listdir("/dev/fd"))


@pytest.mark.parametrize("case", range(30))
def test_rotating_log_fds_do_not_accumulate_across_cases(case, tmp_path):
    daemon_ops.append_rotating(str(tmp_path / "daemon.log"), f"case {case}")
    _SAMPLES.append(_open_fd_count())
    if case == 29:
        delta = _SAMPLES[-1] - _SAMPLES[0]
        assert delta < 5, (
            "rotating-log handlers are accumulating fds across tests — the "
            "leg's per-test tmp paths each add a permanent fd because "
            "daemon_ops._handlers is never purged "
            f"(samples per case: {_SAMPLES})"
        )
