"""t_0d151a98 — NFS client-wedge law for the NAS stream (RED-FIRST repros).

Root cause (t_e25da8f9, with stack evidence): a macOS NFSv4 CLIENT wedge
blocks open()/opendir of every path under the mount IN EVERY PROCESS while
the host still answers ping at sub-millisecond latency and nfsstat shows the
OPEN never reaches the wire. The daemon's probe is the only routine COLD
opendir on this host; the "instant from the shell" readings were attr-cached
stat ops. Consequences this file pins:

1. The probe verdict must not depend on a listdir COUNT — that is exactly the
   wedging op. A stat-family liveness answer is sufficient; the decorative
   cached-items count must not sit on the verdict path.
2. A probe timeout whose host STILL answers ping is a DIFFERENT condition from
   "NAS down" and must carry the named verdict 'nfs-client-wedge (remount
   needed)'.
3. Once latched, the check must NOT re-probe per tick (no new probe threads,
   no per-tick ping); re-probes resume only after a doubling backoff window.

Hermetic: no real mount is touched (NAS_MOUNT points into tmp dirs), ping is
always stubbed, and every hanging thread is released at teardown via the
_events registry below.
"""
import os
import threading
import time

import pytest

from hscc_daemon import health, serving


_events = []


@pytest.fixture(autouse=True)
def _release_hanging_threads():
    """Every hanging helper waits on `while not ev.wait(0.02)` — setting all
    registered events at teardown lets the abandoned daemon threads exit.

    Also fences the wedge latch BOTH ways (PR 1078 review N2): a `-k` subset
    must never inherit a latch from an earlier case, and this file's fake-
    clock latch must never leak into a later one (the latch stores raw
    injected-clock values, meaningless to any other file's clock)."""
    health.reset_nas_wedge_state()
    yield
    for ev in _events:
        ev.set()
    health.reset_nas_wedge_state()


def _hang(label):
    """A callable that blocks forever yet is releasable at teardown."""
    ev = threading.Event()
    _events.append(ev)

    def _fn(*args, **kwargs):
        while not ev.wait(0.02):
            pass
        raise AssertionError(f"release fired without the test releasing first ({label})")

    return _fn


class _Clock:
    def __init__(self):
        self.t = 1_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path, monkeypatch):
    """check_nas with a stubbed mount table, a counting _probe_mount stub, a
    stubbed ping seam and an injectable monotonic clock.

    Yields a callable `configure(hang_probe=False, ping=..., t0=...)` returning
    (probe_calls, ping_calls) recorders.
    """
    state_calls = []
    probe_calls = []
    ping_calls = []
    latest = {}
    nas_mount = tmp_path / "nas"
    nas_mount.mkdir()
    (nas_mount / "hub").mkdir()  # expected content marker

    monkeypatch.setattr(health, "log", lambda *a, **kw: None)
    monkeypatch.setattr(health, "write_state",
                        lambda name, data: state_calls.append((name, data)))
    monkeypatch.setattr(health, "NAS_MOUNT", str(nas_mount))
    monkeypatch.setattr(health, "NAS_PROBE_TIMEOUT", 0.05)

    def configure(hang_probe=False, ping=True, t0=1000.0,
                  backoff_initial=60.0, backoff_max=900.0):
        """(Re)install the seams. A RE-config keeps the wedge latch state (so
        a test can flip a wedged probe to a healthy one); the first call of a
        test — or an explicit reset_nas_wedge_state() — starts clean."""
        clock = _Clock()
        clock.t = t0
        latest["clock"] = clock
        monkeypatch.setattr(health, "_nas_now", clock)
        monkeypatch.setattr(health, "NAS_WEDGE_BACKOFF_INITIAL", backoff_initial)
        monkeypatch.setattr(health, "NAS_WEDGE_BACKOFF_MAX", backoff_max)

        def probe(path):
            probe_calls.append(path)
            if hang_probe:
                # Announce liveness BEFORE blocking, so a thread count taken
                # after check_nas returns is race-free (the bounded thread
                # is alive-and-hung by then, not still starting).
                probe.running.set()
                _hang("probe")()
            return {
                "parent_dev": 1, "st_dev": 2,
                "disk_total": "100G", "disk_used": "40G",
                "disk_avail": "60G", "disk_pct": "40.0%",
                "has_huggingface": True, "has_hub": True,
                "has_memori": False,
            }

        def answers_ping():
            ping_calls.append("ping")
            return ping

        probe.running = threading.Event()
        latest["probe"] = probe
        monkeypatch.setattr(health, "_probe_mount", probe)
        monkeypatch.setattr(health, "_host_answers_ping", answers_ping)
        if not configure.configured:
            configure.configured = True
            health.reset_nas_wedge_state()
        return probe_calls, ping_calls

    configure.configured = False

    e = _NasEnv()
    e.state_calls = state_calls
    e.configure = configure
    e.nas_mount = str(nas_mount)

    def wait_probe_running():
        ev = getattr(latest.get("probe"), "running", None)
        assert ev is not None and ev.wait(2.0), "hung probe thread never ran"

    def advance(seconds):
        latest["clock"].t += seconds

    def current_time():
        return latest["clock"].t

    e.wait_probe_running = wait_probe_running
    e.advance = advance
    e.current_time = current_time
    return e


class _NasEnv:
    """Plain attribute bag for the env fixture (no class-body scoping traps)."""


def _last(state_calls):
    name, data = state_calls[-1]
    assert name == "nas"
    return data


# ── (a) the verdict path is free of the wedging OPEN family ────────────────

def test_probe_mount_makes_no_open_family_calls(tmp_path, monkeypatch):
    """REGRESSION (t_e25da8f9): _probe_mount must not OPEN anything — the
    listdir of the huggingface dir was the only OPEN-family call on the
    verdict path, and an OPEN is exactly what never returns on a wedged
    NFSv4 client. os.scandir is the CPython body of os.listdir (and of any
    count-style enumeration), so it is fenced here too; the stat-family reads
    run for real against a tmp dir."""
    monkeypatch.setattr(os, "scandir", _hang("scandir"))
    nas = tmp_path / "nas"
    (nas / "huggingface").mkdir(parents=True)
    for name in ("a", ".b"):
        (nas / "huggingface" / name).mkdir()
    done, r = health._run_bounded(health._probe_mount, 1.0, str(nas))
    assert done is True, "_probe_mount blocked in an OPEN-family call"
    assert r.get("has_huggingface") is True
    assert r.get("has_hub") is False
    assert "huggingface_cached_items" not in r, \
        "the listdir COUNT must not be gathered at all — it is the wedging op"
    assert "probe_error" not in r


def test_verdict_is_not_gated_on_the_listdir_count(env, monkeypatch):
    """A hung os.scandir (the listdir body) may not decide the verdict: with
    the OPEN family fenced but the stat-family healthy, the check must still
    report the mount healthy."""
    probe_calls, _ = env.configure(ping=True)
    monkeypatch.setattr(os, "scandir", _hang("scandir"))
    assert health.check_nas() is True
    assert _last(env.state_calls)["details"].get("verdict") == "healthy"


# ── (b) the NAMED wedge verdict ─────────────────────────────────────────────

def test_hung_probe_with_responsive_host_reports_named_wedge(env):
    """Cold probe exceeds the budget while the host still answers ping =>
    the NAMED 'nfs-client-wedge (remount needed)' verdict, ok=False."""
    probe_calls, ping_calls = env.configure(hang_probe=True, ping=True)
    t0 = time.monotonic()
    assert health.check_nas() is False
    assert time.monotonic() - t0 < 3.0, "check_nas must return on the probe budget"
    data = _last(env.state_calls)
    assert data["ok"] is False
    assert data["details"]["verdict"] == "nfs-client-wedge"
    assert "nfs-client-wedge (remount needed)" in data["details"]["message"]
    assert "timed out" in data["details"]["message"]
    assert probe_calls and ping_calls


def test_timeout_without_ping_answer_is_nas_down_not_wedge(env):
    """Probe timeout + host NOT answering ping => the distinct 'nas-down'
    verdict, and NO wedge latch (that state must keep probing per tick)."""
    probe_calls, _ = env.configure(hang_probe=True, ping=False)
    assert health.check_nas() is False
    data = _last(env.state_calls)
    assert data["details"]["verdict"] == "nas-down"
    assert "timed out" in data["details"]["message"]
    assert "nfs-client-wedge" not in data["details"]["message"]
    assert health.NAS_WEDGE_STATE["since"] is None
    probe_calls.clear()
    assert health.check_nas() is False          # second tick: no latch => it probes
    assert len(probe_calls) == 1


def test_unresolved_host_timeout_is_timeout_without_either_named_call(env):
    """When the NAS host is not resolvable (None), a probe timeout stays the
    pre-change 'timed out' outcome: neither 'nas-down' nor a wedge verdict,
    and no latch — the wedge claim REQUIRES a ping answer."""
    probe_calls, ping_calls = env.configure(hang_probe=True, ping=None)
    assert health.check_nas() is False
    data = _last(env.state_calls)
    assert "timed out" in data["details"]["message"]
    assert "nfs-client-wedge" not in data["details"]["message"]
    assert data["details"]["verdict"] == "probe-timeout"
    assert len(ping_calls) == 1        # asked ONCE, answered None — never execed
    assert health.NAS_WEDGE_STATE["since"] is None


def test_hung_existence_gate_still_names_the_wedge(env, monkeypatch):
    """The existence gate at the TOP of the check is a probe too: a hung
    existence probe with a responsive host must produce the SAME named
    verdict, not the old bare 'existence probe timed out'."""
    probe_calls, _ = env.configure(ping=True)   # _probe_mount returns fast
    monkeypatch.setattr(health, "_probe_exists", _hang("exists"))
    assert health.check_nas() is False
    data = _last(env.state_calls)
    assert data["details"]["verdict"] == "nfs-client-wedge"
    assert "nfs-client-wedge (remount needed)" in data["details"]["message"]
    assert probe_calls == []                    # existence gate stopped the ladder


# ── (b2) the ping answer, driven UN-stubbed (PR 1078 review round 1) ───────
#
# The nine cases above all stub `_host_answers_ping` WHOLE, which left its
# own answer-decision untested — and the shipped parse was a GNU/Linux
# string (" 0% packet loss"): the macOS ping this classifier exists for
# prints a DECIMAL rate ("0.0%"), so a host that ANSWERED parsed as down and
# the named wedge + latch (clauses b/c) never fired on the only platform the
# defect has. These cases drive the REAL function with only `run_cmd`
# stubbed. Nothing here execs: run_cmd is always a stub and the host is
# always a TEST-NET address (run_cmd would be the only exec path).

# The suite-wide autouse `_hermetic_nas_ping` replaces the module ATTRIBUTE
# only, at each test's setup, so at this module's IMPORT time (collection,
# before any fixture runs) the attribute is still the production function.
# Pinning it here lets every case below install and drive the real parse.
_PROD_HOST_ANSWERS_PING = health._host_answers_ping

# Measured summary lines, not imagined ones. macOS/BSD ping (this host)
# prints '0.0% packet loss'; GNU coreutils prints '0% packet loss'.
_MACOS_PING_OK = ("PING 192.0.2.99 (192.0.2.99) 56 data bytes\n"
                  "64 bytes from 192.0.2.99: icmp_seq=0 ttl=64 time=0.3 ms\n"
                  "--- 192.0.2.99 ping statistics ---\n"
                  "1 packets transmitted, 1 packets received, 0.0% packet loss\n"
                  "round-trip min/avg/max/stddev = 0.3/0.3/0.3/0.0 ms")
_LINUX_PING_OK = ("PING 192.0.2.99 (192.0.2.99) 56(84) bytes of data.\n"
                  "64 bytes from 192.0.2.99: icmp_seq=1 ttl=64 time=0.3 ms\n"
                  "--- 192.0.2.99 ping statistics ---\n"
                  "1 packets transmitted, 1 received, 0% packet loss, time 0ms")


def _drive_answers_ping(monkeypatch, run_result=None, run_raises=None):
    """Install the UN-stubbed parse over a stubbed run_cmd + TEST-NET host.

    Returns (answer, calls) where calls records (argv, kwargs) per run_cmd
    invocation. `run_result` is the dict the real util.run_cmd would return
    (ok flag + folded output); `run_raises` simulates an exec that dies.
    """
    calls = []

    def fake_run_cmd(argv, **kwargs):
        calls.append((argv, kwargs))
        if run_raises is not None:
            raise run_raises
        return run_result

    monkeypatch.setattr(health, "_host_answers_ping", _PROD_HOST_ANSWERS_PING)
    monkeypatch.setattr(serving, "NAS_HOST", "192.0.2.99")
    monkeypatch.setattr(health, "run_cmd", fake_run_cmd)
    return _PROD_HOST_ANSWERS_PING(), calls


def test_macos_ping_ok_answers_true(monkeypatch):
    """REGRESSION (PR 1078 review): the measured macOS summary face
    ('0.0% packet loss', rc 0) IS an answer. The shipped GNU-only needle
    read it as down => the named wedge never fires on this platform."""
    answer, calls = _drive_answers_ping(
        monkeypatch, {"ok": True, "output": _MACOS_PING_OK, "stderr": ""})
    assert answer is True, ("a completed rc-0 ping is an answer on EVERY "
                            "platform; do not gate on one ping's summary format")
    # Pin the bounded budget too: exactly one `-c 1` ping of the HOST, on
    # the ping budget — never of the mount path.
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert argv == ["ping", "-c", "1", "-t", str(int(health.NAS_PING_TIMEOUT)),
                    "192.0.2.99"]
    assert kwargs.get("timeout") == health.NAS_PING_TIMEOUT + 1


def test_linux_ping_ok_answers_true(monkeypatch):
    """The GNU face stays True too — the answer must not depend on the
    summary format on either platform."""
    answer, _ = _drive_answers_ping(
        monkeypatch, {"ok": True, "output": _LINUX_PING_OK, "stderr": ""})
    assert answer is True


def test_ping_timeout_face_is_not_an_answer(monkeypatch):
    """util.run_cmd's own timeout shape (ok=False, 'Command timed out') is
    'no answer' => False => a probe timeout classifies as nas-down, never
    as the named wedge (the wedge claim REQUIRES an audible answer)."""
    answer, _ = _drive_answers_ping(
        monkeypatch,
        {"ok": False, "output": "Command timed out after 3s", "stderr": ""})
    assert answer is False


def test_ping_full_loss_face_is_not_an_answer(monkeypatch):
    """A completed run with 100% loss exits non-zero (ok=False) — down."""
    answer, _ = _drive_answers_ping(
        monkeypatch,
        {"ok": False,
         "output": "1 packets transmitted, 0 packets received, "
                   "100.0% packet loss",
         "stderr": ""})
    assert answer is False


def test_raising_run_cmd_degrades_to_none(monkeypatch):
    """An exec that DIES (missing binary) is 'could not ask' — None, the
    same unclassified posture as an unresolved host. It must never
    propagate: check_nas has no catch on this path."""
    answer, calls = _drive_answers_ping(
        monkeypatch, run_raises=OSError(2, "No such file or directory"))
    assert answer is None
    assert len(calls) == 1                     # asked once, died, no retry


def test_raising_run_cmd_never_crashes_the_check(env, monkeypatch):
    """End-to-end: hung probe + a ping exec that dies => check_nas still
    RETURNS False with the bare 'probe-timeout' verdict (pre-change shape),
    publishes state, and does NOT latch."""
    probe_calls, _ = env.configure(hang_probe=True, ping=True)
    monkeypatch.setattr(health, "_host_answers_ping", _PROD_HOST_ANSWERS_PING)
    monkeypatch.setattr(serving, "NAS_HOST", "192.0.2.99")

    def boom(argv, **kwargs):
        raise OSError(2, "No such file or directory")

    monkeypatch.setattr(health, "run_cmd", boom)
    assert health.check_nas() is False         # raises pre-fix => case errors
    env.wait_probe_running()                   # hung thread is teardown-released
    data = _last(env.state_calls)
    assert data["details"]["verdict"] == "probe-timeout"
    assert "nfs-client-wedge" not in data["details"]["message"]
    assert health.NAS_WEDGE_STATE["since"] is None
    assert len(probe_calls) == 1               # the check itself ran, once


def test_placeholder_host_is_never_asked(monkeypatch):
    """Unresolved/placeholder NAS_HOST => None WITHOUT touching run_cmd —
    the never-probe-the-placeholder rule, pinned with the parse exposed."""
    calls = []
    monkeypatch.setattr(health, "_host_answers_ping", _PROD_HOST_ANSWERS_PING)
    monkeypatch.setattr(serving, "NAS_HOST", "192.0.2.20")   # the default
    monkeypatch.setattr(health, "run_cmd",
                        lambda argv, **kw: calls.append(argv))
    assert health._host_answers_ping() is None
    assert calls == [], "the documentation placeholder must never be pinged"


# ── (c) latch + backoff ─────────────────────────────────────────────────────

def test_wedge_latches_and_no_per_tick_reprobe(env):
    """REGRESSION (the 22:23/22:38 abandoned-thread class): once a wedge is
    latched, per-tick calls must spawn NO new probe threads, must not ping,
    and must keep re-publishing the named verdict."""
    probe_calls, ping_calls = env.configure(hang_probe=True, ping=True)
    assert health.check_nas() is False          # latches
    env.wait_probe_running()                    # the abandoned thread is hung
    n0 = len(threading.enumerate())
    assert health.NAS_WEDGE_STATE["since"] is not None
    assert health.NAS_WEDGE_STATE["next_probe_at"] > 1000.0
    probe_calls.clear()
    ping_calls.clear()

    for _ in range(3):
        assert health.check_nas() is False
        data = _last(env.state_calls)
        assert data["details"]["verdict"] == "nfs-client-wedge"
        assert "nfs-client-wedge (remount needed)" in data["details"]["message"]
    assert probe_calls == [], "latched wedge must not re-run the probe"
    assert ping_calls == [], "latched wedge must not re-ping"
    assert len(threading.enumerate()) == n0, "latched ticks spawned new threads"


def test_wedge_backoff_doubles_and_caps(env):
    """Each re-detected wedge doubles the re-probe window (60 -> 120 -> 240
    -> 480 -> 900 and stays capped), and a tick inside the window never
    probes."""
    health.reset_nas_wedge_state()
    probe_calls, _ = env.configure(hang_probe=True, ping=True, t0=0.0,
                                   backoff_initial=1.0, backoff_max=4.0)
    expected = [1.0, 2.0, 4.0, 4.0]             # doubles, then caps
    edges = []
    for step, window in enumerate(expected):
        assert health.check_nas() is False
        env.wait_probe_running()
        assert health.NAS_WEDGE_STATE["backoff_seconds"] == pytest.approx(window), \
            f"after wedge #{step + 1}"
        edges.append((env.current_time(),
                      health.NAS_WEDGE_STATE["next_probe_at"]))
        probe_calls.clear()
        # a tick just INSIDE the window: still latched, no probe
        env.advance(0.1)
        assert health.check_nas() is False
        assert probe_calls == [], "probed inside the backoff window"
        # advance to the window edge: the tick there re-probes (and re-wedges)
        env.advance(window - 0.1)
    # 4 wedges = 3 re-probes; each re-probe happened during a step that
    # cleared the recorder, so nothing may remain — and each edge tick had
    # to run (proven by the next wedge being RECORDED above).
    assert len(probe_calls) == 0, (
        "a latched window leaked a probe after the last edge; "
        f"t vs next_probe_at at each edge: {edges}")


def test_healthy_check_clears_the_latch(env):
    """A healthy tick clears the wedge latch, so the NEXT timeout can latch
    fresh — the latch must not be a permanent silence."""
    probe_calls, _ = env.configure(hang_probe=True, ping=True)
    assert health.check_nas() is False
    assert health.NAS_WEDGE_STATE["since"] is not None

    # next tick, PAST the backoff window, now SUCCEEDS (re-config keeps the
    # latch; the fresh clock starts beyond it, so the re-probe is permitted)
    env.configure(hang_probe=False, ping=True, t0=1061.0)
    assert health.check_nas() is True
    assert health.NAS_WEDGE_STATE["since"] is None
    data = _last(env.state_calls)
    assert data["details"]["verdict"] == "healthy"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
