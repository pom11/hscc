"""AUDIT t_f73d5f21 repros — one test per CONFIRMED finding.

Each test asserts the CORRECT law (never the bug), so it is red at the
audited revision and green once the finding is fixed. The markers are
deleted finding-by-finding as the fixes land; a marker whose test passes
is a strict-xfail failure, so a fix can never leave a stale marker
behind.

The audit's own drivers were fenced one-shot rigs (subprocess stubbed,
HOME sealed) that were deleted after the run; these are the in-repo,
hermetic forms of the same probes — no argv reaches a real binary.
"""

import importlib.util
import io
import sys
import json
from datetime import datetime, timedelta, timezone

import pytest

from hscc_daemon import gateway_leak as gl
from hscc_daemon.tests import test_gateway_leak as base

_CFG = base._cfg
_TICK = base._tick
_holds_state = base._holds_state
_StartCli = base._StartCli

AUDIT = "t_f73d5f21"

NO_SWAP_MAC = "total = 0.00M used = 0.00M free = 0.00M"
NO_SWAP_LINUX = "MemTotal:  32768 kB\nSwapTotal:       0 kB\nSwapFree:         0 kB\n"


# ── F1 / F3 — a host with NO swap configured is not a swap-exhausted host ──

def test_no_swap_host_reads_as_unknown_not_zero(tmp_path, monkeypatch):
    """`_default_swap_free_mb` must return None (UNKNOWN), never 0.0, when
    the host has no swap at all.

    "Free swap" has no meaning on a host with zero swap capacity, and
    UNKNOWN acts on nothing is this module's own discipline (every parse
    failure path returns None). Reading it as 0 makes the ceiling arm
    permanently true: on main a healthy gateway is kickstarted WITHOUT
    the drain once per rate window, and even under the materiality gate a
    4-8 GB gateway still is (F3).

    The leg's autouse seal replaces the default samplers with `None`
    stubs (conftest._hermetic_gateway_leak_sampling), so this case drives
    a FRESH, unsealed copy of the module — top-level import has no side
    effects, and the sampling only ever reaches the monkeypatched probe
    and the StringIO below. No host read happens either way.
    """
    spec = importlib.util.spec_from_file_location("hscc_daemon._gl_unsealed",
                                                 gl.__file__)
    real = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = real                    # resolves the relative imports
    try:
        spec.loader.exec_module(real)
    finally:
        sys.modules.pop(spec.name, None)
    assert real._default_swap_free_mb is not gl._default_swap_free_mb

    seen = {}

    def _probe(argv, timeout=None):
        seen["argv"] = list(argv)
        return NO_SWAP_MAC

    monkeypatch.setattr(real, "_probe_argv", _probe)
    assert real._default_swap_free_mb() is None
    assert seen["argv"], "the probe never ran — the None is not the fix"

    monkeypatch.setattr("sys.platform", "linux")     # restored by the mark
    opener_seen = {}

    def _open(path, *a, **k):
        opener_seen["path"] = str(path)
        return io.StringIO(NO_SWAP_LINUX)

    monkeypatch.setattr("builtins.open", _open)
    assert real._default_swap_free_mb() is None
    assert opener_seen["path"].endswith("/proc/meminfo")

    # A host WITH swap capacity keeps the exhausted reading (the fix is
    # about capacity, not about the number 0).
    monkeypatch.setattr(real, "_probe_argv", lambda argv, timeout=None:
                        "total = 2.00G used = 2.00G free = 0.00M")
    monkeypatch.setattr("sys.platform", "darwin")
    assert real._default_swap_free_mb() == 0.0


# ── F2 — the host-pressure stamp must not put a string in ok ─────────────

def test_host_pressure_stamp_ok_stays_boolean(tmp_path):
    """ok is a BOOLEAN contract field; the WARN lives in the detail.

    The package's established warn shape (verify.py's own convention, as
    documented by cron_watchers / proxy_router) is `ok: True` plus a
    "WARN:"-prefixed detail, precisely so no consumer has to learn a
    third state. A string in `ok` is invisible to verify's
    `ok is False` sweep and truthy to trigger's `not ok` test.
    """
    _ok, st = _TICK(tmp_path, footprint=1.7, swap=303.0)
    assert st["status"] == "host-pressure-swap-low"
    assert isinstance(st["ok"], bool), f"ok is {type(st['ok']).__name__}"
    assert st["host_pressure"].startswith("WARN:")


def test_host_pressure_warn_surfaces_on_both_consumer_surfaces(tmp_path):
    """Flipping ok to True may not make the episode INVISIBLE.

    The sweep composes its own detail from the files, so a healthy
    stream's named WARN needs a channel: a top-level string starting
    with "WARN: " is surfaced verbatim by check_daemon_streams (row
    stays ok=True — a WARN is not a fault), and the `hscc status`
    table's _status_for renders such a stamp as WARN, never OK.
    """
    from hscc_daemon import verify
    from hscc_daemon.cli import _status_for

    _ok, st = _TICK(tmp_path, footprint=1.7, swap=303.0)
    state = tmp_path / "state"
    state.mkdir()
    (state / "gateway_leak.json").write_text(json.dumps(st))
    res = verify.check_daemon_streams(state_dir=str(state))
    assert res["ok"] is True, res["detail"]
    assert "gateway_leak.json" in res["detail"] and "WARN: swap free" \
        in res["detail"], res["detail"]

    # The failure path keeps the law (F2's aside rule): a WARN is never
    # hidden behind another stream's real failure.
    (state / "nas.json").write_text(json.dumps({
        "ok": False,
        "last_check": datetime.now(timezone.utc).isoformat(),
    }))
    res = verify.check_daemon_streams(state_dir=str(state))
    assert res["ok"] is False
    assert "WARN: swap free" in res["detail"], res["detail"]

    # CLI surface: the row shows WARN, not the old string-in-ok hack
    # and not a plain OK.
    assert _status_for(st)[0] == "WARN"


def test_healthy_stamp_without_warn_detail_stays_plain_ok(tmp_path):
    """Negative control: no "WARN:" field, no WARN on any surface."""
    from hscc_daemon import verify
    from hscc_daemon.cli import _status_for

    _ok, st = _TICK(tmp_path)          # the healthy tick
    state = tmp_path / "state"
    state.mkdir()
    (state / "gateway_leak.json").write_text(json.dumps(st))
    res = verify.check_daemon_streams(state_dir=str(state))
    assert res["ok"] is True
    assert "WARN" not in res["detail"], res["detail"]
    assert _status_for(st) == ("OK", "✓")


# ── F4 — a second episode may never clobber a KEPT (unreleased) trail ────

def test_second_episode_plan_merges_the_kept_trail(tmp_path, monkeypatch):
    """Episode 2's plan-persist must UNION with a trail it does not own.

    The trail is the ONLY thing release_recorded_holds can replay, and
    the release path logs the promise "the holds entry is KEPT, so the
    next daemon start retries the same list" that this write destroys.
    Cards blocked on a reason ending "resumes automatically" with no
    trail are the forever-block class.
    """
    from hscc_daemon import kanban_pause as kp

    reason = f"{gl.HOLD_REASON_PREFIX} (threads 4489 > 1500) — do not " \
             "dispatch; resumes automatically"
    path = str(tmp_path / "gateway-leak-state.json")
    gl._save_record({"last_restart_at": 900.0,
                     "holds": gl._holds_doc(reason,
                                            {"alpha-board": ["t_episode_1"]})},
                    path)

    cli = _StartCli({"beta-board": {"t_new": "ready"}}, {})
    monkeypatch.setattr(kp, "write_refusal", lambda board: "")
    monkeypatch.setattr(kp, "list_cards_ok",
                        lambda board, run=None: (True, [
                            {"id": "t_new", "status": "ready"}]))
    monkeypatch.setattr(gl, "_enum_boards_ok", lambda: (True, ["beta-board"]))

    held = gl._default_hold_dispatch(reason, run_hermes=cli, record_path=path)
    assert held == {"beta-board": ["t_new"]}

    doc = json.loads(open(path).read())[gl.HOLDS_KEY]
    assert sorted(doc["boards"].get("alpha-board", [])) == ["t_episode_1"], \
        "episode 1's unreleased trail was clobbered"
    assert sorted(doc["boards"].get("beta-board", [])) == ["t_new"]
    assert doc["reason"] == reason and doc["armed_at"]  # the trail's identity

    # An entry that is NOT ours is never rewritten — and an
    # un-persistable plan blocks NOTHING.
    gl._save_record({"holds": {"reason": "someone else", "boards":
                               {"alpha-board": ["t_mine"]}}}, path)
    before = len(cli.calls)
    assert gl._default_hold_dispatch(reason, run_hermes=cli,
                                     record_path=path) == {}
    assert json.loads(open(path).read())[gl.HOLDS_KEY]["reason"] == \
        "someone else"
    assert not [c for c in cli.calls[before:] if c[2] == "block"], \
        "blocked despite an un-mergeable trail (the forever-block class)"


# ── F5 — a full drain window must not read as a stale stream ────────────

def test_full_drain_window_is_not_reported_stale(tmp_path):
    """verify must tolerate a stamp aged past 600 s on this stream.

    The sequence is drain_timeout 600 + kickstart up to 30 + restart
    verify 60 + the release loop, all before the tail stamp. A guard
    executing its one designed duty is the case the cadence comment
    promises verify "never cries wolf" on.

    FIXED t_125ea21a (option b): the stream DECLARES its worst-case tick
    duration (``gateway_leak.worst_case_tick_s``) through the
    ``daemon_ops.declared_worst_cases`` registry, and verify's
    per-stream limit widens to ``declared + jitter`` (780 s here). The
    700 s mid-drain stamp is inside that bound; the 600 s floor still
    judges every stream that declares nothing.
    """
    from hscc_daemon import verify

    state = tmp_path / "state"
    state.mkdir()
    (state / "gateway_leak.json").write_text(json.dumps({
        "ok": True, "status": "restarted",
        "last_check": (datetime.now(timezone.utc)
                       - timedelta(seconds=700)).isoformat(),
    }))
    res = verify.check_daemon_streams(state_dir=str(state))
    assert res["ok"] is True, res["detail"]
    assert "gateway_leak" not in res["detail"]


# ── F7 — the rate window must bound the lockout, not just re-entry ───────

def test_clock_step_back_does_not_stretch_the_lockout():
    """1 h of forward clock skew must not inflate a 6 h window to 7 h."""
    cfg = _CFG()
    now = 1_000_000.0
    out = gl.run_restart(cfg, {"last_restart_at": now + 3600.0}, "threads",
                         now=now, ceiling=False,
                         hold_fn=lambda r: {}, running_fn=lambda: 0,
                         release_fn=lambda h: [], kickstart_fn=lambda: {},
                         gateway_ok_fn=lambda: True, sleep_fn=lambda s: None,
                         emit_fn=lambda *a, **k: None,
                         save_fn=lambda rec, path=None: None,
                         record_path=None)
    assert out["action"] == "rate-limited"
    assert out["seconds_until_next"] <= cfg["rate_limit_s"], out
