"""Declared worst-case tick durations (AUDIT t_f73d5f21 F5, fix t_125ea21a).

The mechanism: a stream DECLARES how long one legal tick may TAKE
(gateway_leak: drain 3600 + kickstart 30 + restart-verify 60 = 3690 s), the
``daemon_ops.declared_worst_cases`` registry carries the declaration, and
both staleness consumers — ``verify.check_daemon_streams`` and
``report_audit.rows_from_states`` — widen that stream's limit to
``declared + jitter`` (90 s), identically. These tests pin the formula,
the registry, the widening-only law, the fail-open shapes, and — the
point of the mechanism — the two surfaces never DISAGREE.
"""

from datetime import datetime, timedelta, timezone
import json

from hscc_daemon import daemon_ops, gateway_leak as gl, report_audit as ra
from hscc_daemon import verify

NOW = datetime(2026, 12, 28, 12, 0, 0, tzinfo=timezone.utc)
# fixture-clock: 2026-12-28T12:00Z — the anchor above, the ONE clock the
# report_audit-side age claims are judged by: every those-cases stamp is
# written from NOW (`_aged`) and read only through an explicit `now=NOW`.
# No report_audit case lets the code answer from the wall clock. The
# verify-side cases are the second honest shape (test_cron_watchers'
# division): they carry NO literal anchor — `_streams_stamp` writes at
# the real writer's clock, and `check_daemon_streams` (which takes no
# now= seam) reads the same runtime clock, so the AGE deltas are the
# only facts judged and the verdict cannot move with the calendar date
# pytest happens to run on. Enforced by test_single_clock_rule.py, not
# by this comment.


def _aged(seconds):
    return (NOW - timedelta(seconds=seconds)).isoformat()


def _streams_stamp(seconds):
    # verify.check_daemon_streams compares against REAL now (it takes no
    # now= seam), so a file-driven age must be anchored to the real clock.
    return json.dumps({
        "ok": True,
        "timestamp": (datetime.now(timezone.utc)
                      - timedelta(seconds=seconds)).isoformat()})


# ── the declaration itself lives next to the code that spends it ────────

def test_declaration_sums_the_modules_own_budgets():
    # 3600 drain + 30 kickstart (_run_argv's own ceiling) + 60 green-poll.
    assert gl.worst_case_tick_s() == 3690.0
    # Follows the injected config, not a constant: the number is a SUM
    # of the module's budgets, so re-tuning one moves the declaration.
    assert gl.worst_case_tick_s(
        {"planned_drain_s": 0.0, "restart_verify_timeout_s": 5.0}) == 35.0


def test_registry_carries_the_declaration():
    assert daemon_ops.declared_worst_cases() == {"gateway_leak": 3690.0}


# ── verify: the declared arm of _limit_for ──────────────────────────────

def _streams(tmp_path, stamp_age_s, **kw):
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    (state / "x.json").write_text(_streams_stamp(stamp_age_s))
    return verify.check_daemon_streams(state_dir=str(state), **kw)


def test_declared_duration_widens_only_that_stream(tmp_path):
    ok = _streams(tmp_path, 950, stream_intervals={"x": 60},
                  stream_worst_cases={"x": 900})
    assert ok["ok"] is True, ok["detail"]          # 950 <= 900 + 90
    dead = _streams(tmp_path, 1000, stream_intervals={"x": 60},
                    stream_worst_cases={"x": 900})
    assert dead["ok"] is False                     # 1000 > 990 — caught
    assert "x.json: stale" in dead["detail"]


def test_undeclared_stream_is_judged_exactly_as_before(tmp_path):
    # The 600 s flat floor still bites every stream that declares nothing.
    stale = _streams(tmp_path, 700, stream_intervals={"x": 60},
                     stream_worst_cases={})
    assert stale["ok"] is False
    assert "x.json: stale" in stale["detail"]


def test_declaration_never_tightens_below_the_cadence_rule(tmp_path):
    # interval 900 -> cadence limit 2*900+90 = 1890; a declaration of 100
    # must not pull the limit down to the 600 floor.
    ok = _streams(tmp_path, 1500, stream_intervals={"x": 900},
                  stream_worst_cases={"x": 100})
    assert ok["ok"] is True, ok["detail"]


def test_junk_declaration_is_inert(tmp_path):
    # A non-numeric declaration falls back to the plain rule (700 > 600
    # => stale) — fail-visible, never a silently-wide tolerance.
    stale = _streams(tmp_path, 700, stream_intervals={"x": 60},
                     stream_worst_cases={"x": "900"})
    assert stale["ok"] is False
    assert "x.json: stale" in stale["detail"]


# ── report_audit: the mirrored arm ──────────────────────────────────────

def _rows(declared, stamp_age_s):
    states = {"x": {"ok": True, "timestamp": _aged(stamp_age_s)}}
    rows = ra.rows_from_states(
        states, now=NOW, intervals={"x": 60},
        declared_worst_cases=declared)
    assert len(rows) == 1
    return rows[0]


def test_rows_honour_the_declaration():
    assert _rows({"x": 900}, 950)["status"] == ra.VERIFIED
    assert _rows({"x": 900}, 1000)["status"] == ra.STALE
    assert _rows({}, 950)["status"] == ra.STALE   # undeclared = as before


def test_surfaces_never_disagree(tmp_path):
    # The whole point of ONE mirrored formula: a mid-drain stamp cannot
    # read healthy on one surface and stale on the other. Drive BOTH
    # with the same injected numbers at the same ages.
    for age, streams_ok, audit_status in ((700, True, ra.VERIFIED),
                                          (781, False, ra.STALE)):
        res = _streams(tmp_path, age, stream_intervals={"x": 60},
                       stream_worst_cases={"x": 690})
        assert res["ok"] is streams_ok, (age, res)
        assert _rows({"x": 690}, age)["status"] == audit_status, age


# ── the live default path (what cli.py:691 and the daemon get) ──────────

def test_gateway_leak_default_live_registry_is_green_at_700s():
    # No injections: the default reads daemon_ops.declared_worst_cases().
    states = {"gateway_leak": {"ok": True, "timestamp": _aged(700)}}
    rows = {r["name"]: r for r in ra.rows_from_states(states, now=NOW)}
    assert rows["gateway_leak"]["status"] == ra.VERIFIED
