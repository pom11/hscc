"""RT-1 reporting self-audit (t_b6345dfc): blind rows become NAMED findings.

Pins, per the card's DoD: the N-threshold, the naming, both faces of the
verdict law, reset-on-verify, the config knob, the counter persistence,
and the ``hscc status`` surface (findings appear only after N
consecutive passes; a clean row never appears).

fixture-clock: this file answers to TWO explicitly-stated clocks, one per
case class, never mixed inside a case. (1) The pure core cases
(classify / rows_from_states / evaluate) take an explicit ``now=NOW``
(2026-12-21T12:00:00Z) literal — no wall clock is read at all, so the
literal is a pure input, shift-invariant. (2) The ``hscc status``
surface cases run on the PROCESS WALL CLOCK end to end: every seed
(fresh AND stale) is written relative to ``datetime.now()`` and the
rendered audit defaults its own ``now`` to the same wall clock, so the
wall shift (wallclock_shift, ±400d) moves seeds and judgement together —
a fixed "stale" instant would become a FUTURE stamp under a backward
shift, which is the two-clock bug this rule exists to catch.
"""
import io
import json
import os
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone

import pytest

NOW = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)


def _ts(seconds_ago):
    return (NOW - timedelta(seconds=seconds_ago)).isoformat()


def _stamp(seconds_ago, ok=True, **extra):
    doc = {"timestamp": _ts(seconds_ago), "ok": ok}
    doc.update(extra)
    return doc


# ── verdict law (classify) ────────────────────────────────────────────

class TestClassify:
    def test_ok_true_is_verified(self):
        from hscc_daemon import report_audit as ra
        row = ra.classify(_stamp(10, ok=True), stream="dgx", now=NOW)
        assert row["status"] == ra.VERIFIED

    def test_ok_false_is_verified_too(self):
        # A check that SEES a failure has verified something — it is a
        # normal red finding elsewhere, never a blind row here.
        from hscc_daemon import report_audit as ra
        row = ra.classify(_stamp(10, ok=False), stream="dgx", now=NOW)
        assert row["status"] == ra.VERIFIED

    def test_ok_none_is_unverifiable_with_its_own_words(self):
        from hscc_daemon import report_audit as ra
        row = ra.classify(_stamp(10, ok=None, reason="sparkrun missing"),
                          stream="dgx", now=NOW)
        assert row["status"] == ra.UNVERIFIABLE
        assert row["reason"] == "sparkrun missing"

    def test_junk_ok_is_unknown(self):
        from hscc_daemon import report_audit as ra
        row = ra.classify(_stamp(10, ok="maybe"), stream="dgx", now=NOW)
        assert row["status"] == ra.UNKNOWN
        assert "'maybe'" in row["reason"]

    def test_missing_stamp_is_unchecked(self):
        from hscc_daemon import report_audit as ra
        row = ra.classify(None, stream="dgx", now=NOW)
        assert row["status"] == ra.UNCHECKED
        assert row["verified_at"] is None

    def test_unreadable_timestamp_is_unchecked(self):
        from hscc_daemon import report_audit as ra
        row = ra.classify({"timestamp": "not-a-date", "ok": True},
                          stream="dgx", now=NOW)
        assert row["status"] == ra.UNCHECKED

    def test_stale_overrides_ok_true(self):
        # A stamp nobody refreshed proves nothing — even ok=True.
        from hscc_daemon import report_audit as ra
        row = ra.classify(_stamp(5000, ok=True), stream="dgx", now=NOW,
                          stale_after_s=600)
        assert row["status"] == ra.STALE
        assert "5000s old (limit 600s)" in row["reason"]
        assert row["verified_at"] == _ts(5000)[:19]

    def test_naive_timestamp_still_adjudicated(self):
        # state.write_state has historically emitted both naive and aware
        # stamps; a naive one is read as UTC, never as a crash.
        from hscc_daemon import report_audit as ra
        row = ra.classify({"timestamp": "2026-12-21T11:59:00", "ok": True},
                          stream="dgx", now=NOW)
        assert row["status"] == ra.VERIFIED


# ── staleness formula = verify's per-stream rule, ONE formula ─────────

class TestStalenessFormula:
    def test_limits_match_verify_rule(self):
        from hscc_daemon import report_audit as ra
        # The three constants mirror verify.check_daemon_streams'
        # function-local (_EXTRA_CYCLES=2, _JITTER_S=90) + max_age_s=600
        # fallback — pinned to the documented values so the two files
        # cannot drift silently.
        assert ra._STALE_FLOOR_S == 600
        assert ra._EXTRA_CYCLES == 2
        assert ra._JITTER_S == 90

    def test_per_stream_limit_discriminates(self):
        # 1200s ago: dgx (60s cadence → 600 floor) is STALE; nas (900s
        # cadence → 2*900+90=1890) is not. One row-set, two verdicts —
        # the flat-window wolf-cry regression this rule exists to stop.
        from hscc_daemon import report_audit as ra
        states = {"dgx": _stamp(1200), "nas": _stamp(1200)}
        rows = {r["name"]: r for r in ra.rows_from_states(
            states, now=NOW, intervals={"dgx": 60, "nas": 900})}
        assert rows["dgx"]["status"] == ra.STALE
        assert rows["nas"]["status"] == ra.VERIFIED

    def test_audited_set_is_the_cadence_map_only(self):
        # Non-stream stamps sharing state/ (launch records, ledgers,
        # cron-watcher stamps) are NOT judged by this audit — they can
        # only ever answer "stale" (the t_a3636f8f false-red class).
        from hscc_daemon import report_audit as ra
        rows = ra.rows_from_states(
            {"proxy_launch": _stamp(999999)}, now=NOW,
            intervals={"dgx": 60})
        assert [r["name"] for r in rows] == ["dgx"]
        assert rows[0]["status"] == ra.UNCHECKED

    def test_unknown_interval_uses_flat_floor(self):
        from hscc_daemon import report_audit as ra
        row = ra.classify(_stamp(700, ok=True), stream="x", now=NOW)
        assert row["status"] == ra.STALE  # no per-stream limit → 600 floor


# ── evaluate: N-threshold, naming, reset-on-verify ────────────────────

def _row(name, status, verified_at=None, reason=None):
    return {"name": name, "status": status, "verified_at": verified_at,
            "reason": reason}


class TestEvaluate:
    def test_n_threshold_boundary(self):
        # RT-1c count law: three COUNTED passes means three distinct
        # blind stamps (three daemon cycles) — re-feeding the same stamp
        # counts once. The boundary itself is what this case pins.
        from hscc_daemon import report_audit as ra
        counters = {}
        for i in (1, 2, 3):
            rows = [_row("nas", ra.STALE, f"2026-12-21T10:00:{i:02d}",
                         "old stamp")]
            findings, counters = ra.evaluate(rows, counters, threshold=3,
                                             now=NOW)
            if i < 3:
                assert findings == [], f"pass {i} must stay below N"
        assert len(findings) == 1
        assert findings[0]["misses"] == 3

    def test_naming_is_the_card_contract(self):
        from hscc_daemon import report_audit as ra
        rows = [_row("nas", ra.STALE, "2026-12-21T10:00:00",
                     "stamp is 7200s old (limit 600s)")]
        findings, _ = ra.evaluate(
            rows,
            {"nas": {"misses": 2, "since": "2026-12-21T10:00:00",
                     "reason": "stamp is 7200s old (limit 600s)"}},
            threshold=3, now=NOW)
        assert findings[0]["text"] == (
            "row nas has not verified anything since 2026-12-21T10:00:00: "
            "stamp is 7200s old (limit 600s)")

    def test_never_verified_says_never(self):
        from hscc_daemon import report_audit as ra
        rows = [_row("gateway", ra.UNCHECKED, None,
                     "no stamp has ever been written")]
        findings, counters = ra.evaluate(rows, {}, threshold=1, now=NOW)
        assert findings[0]["text"].startswith(
            "row gateway has not verified anything since never:")
        assert counters["gateway"]["misses"] == 1

    def test_reset_on_verify(self):
        # Each COUNTED blind pass carries a NEW blind stamp (RT-1c count
        # law: one count per new stamp, not per call).
        from hscc_daemon import report_audit as ra

        def blind(sec):
            return [_row("proxy", ra.UNVERIFIABLE,
                         f"2026-12-21T11:00:{sec:02d}", "x")]

        clean = [_row("proxy", ra.VERIFIED, "2026-12-21T11:59:00", None)]
        findings, counters = ra.evaluate(blind(0), {}, threshold=3, now=NOW)
        findings, counters = ra.evaluate(blind(1), counters, threshold=3,
                                         now=NOW)
        assert findings == []
        findings, counters = ra.evaluate(clean, counters, threshold=3,
                                         now=NOW)
        # The verified pass DELETES the entry — the two blind passes before
        # it are history, and the next two after it must stay silent too.
        assert "proxy" not in counters
        findings, counters = ra.evaluate(blind(2), counters, threshold=3,
                                         now=NOW)
        assert findings == []
        findings, counters = ra.evaluate(blind(3), counters, threshold=3,
                                         now=NOW)
        assert findings == []  # still only 2 < 3 — the old 2 did NOT ride along
        findings, counters = ra.evaluate(blind(4), counters, threshold=3,
                                         now=NOW)
        assert len(findings) == 1  # the 3rd fresh blind pass names it

    def test_since_is_kept_from_the_first_catch(self):
        from hscc_daemon import report_audit as ra
        rows_later = [_row("nas", ra.STALE, "2026-12-21T10:00:00", "old")]
        _, counters = ra.evaluate(rows_later, {}, threshold=3, now=NOW)
        assert counters["nas"]["since"] == "2026-12-21T10:00:00"
        # A later pass carries a different (newer) stamp ts — "since" must
        # NOT move forward: it names when the row last verified anything.
        rows2 = [_row("nas", ra.STALE, "2026-12-21T11:00:00", "older still")]
        findings, counters = ra.evaluate(rows2, counters, threshold=3,
                                         now=NOW)
        assert counters["nas"]["since"] == "2026-12-21T10:00:00"

    def test_stays_named_above_threshold(self):
        from hscc_daemon import report_audit as ra
        rows = [_row("nas", ra.STALE, "t", "old")]
        findings, counters = ra.evaluate(
            rows, {"nas": {"misses": 5, "since": "t", "reason": "old"}},
            threshold=3, now=NOW)
        assert len(findings) == 1 and findings[0]["misses"] == 6

    def test_threshold_one_names_on_first_pass(self):
        from hscc_daemon import report_audit as ra
        rows = [_row("nas", ra.STALE, "t", "old")]
        findings, _ = ra.evaluate(rows, {}, threshold=1, now=NOW)
        assert len(findings) == 1

    def test_junk_inputs_never_crash_and_never_verify(self):
        from hscc_daemon import report_audit as ra
        rows = [None, "junk", {"status": "verified"}, {},
                _row("good", ra.UNCHECKED, "t", "r")]
        findings, counters = ra.evaluate(rows, {"good": "junk"}, threshold=1,
                                         now=NOW)
        assert [f["name"] for f in findings] == ["good"]
        assert counters["good"]["misses"] == 1

    def test_unrecognised_status_neither_counts_nor_resets(self):
        from hscc_daemon import report_audit as ra
        counters = {"nas": {"misses": 2, "since": "t", "reason": "old"}}
        findings, counters_next = ra.evaluate(
            [_row("nas", "half-blind")], counters, threshold=3, now=NOW)
        assert findings == []
        # Carried untouched — an un-adjudicable row neither advances nor
        # resets the budget (carry-over is for ABSENT rows; this one is
        # seen but junk, so it must not tick either).
        assert counters_next["nas"]["misses"] == 2
        # Re-adjudicable on the next pass once the caller fixes the row:
        findings, _ = ra.evaluate([_row("nas", ra.STALE, "t", "old")],
                                  counters, threshold=3, now=NOW)
        assert findings[0]["misses"] == 3

    def test_row_absent_from_a_pass_carries_over(self):
        # A surface that renders a SUBSET of rows must not hand the
        # omitted blind rows a fresh budget.
        from hscc_daemon import report_audit as ra
        counters = {"nas": {"misses": 2, "since": "t", "reason": "old"}}
        _, counters_next = ra.evaluate(
            [_row("dgx", ra.VERIFIED, "t2", None)], counters, threshold=3,
            now=NOW)
        assert counters_next == counters

    def test_findings_are_name_sorted(self):
        from hscc_daemon import report_audit as ra
        rows = [_row(n, ra.UNCHECKED, None, "r")
                for n in ("nas", "dgx", "gateway")]
        findings, _ = ra.evaluate(rows, {}, threshold=1, now=NOW)
        assert [f["name"] for f in findings] == ["dgx", "gateway", "nas"]


# ── config N ──────────────────────────────────────────────────────────

class TestConfig:
    def _write(self, path, doc_text):
        path.write_text(doc_text)
        return str(path)

    def test_absent_file_is_the_documented_default(self, tmp_path):
        from hscc_daemon import report_audit as ra
        assert ra.load_config(str(tmp_path / "absent.json")) == 3

    def test_operator_value_wins(self, tmp_path):
        from hscc_daemon import report_audit as ra
        f = self._write(tmp_path / "ra.json", '{"threshold_runs": 1}')
        assert ra.load_config(f) == 1

    def test_floor_is_one(self, tmp_path):
        from hscc_daemon import report_audit as ra
        f = self._write(tmp_path / "ra.json", '{"threshold_runs": 0}')
        assert ra.load_config(f) == 1

    @pytest.mark.parametrize("doc_text", [
        "not json", "[]", '{"threshold_runs": "three"}',
        '{"threshold_runs": true}', "{}",
    ])
    def test_junk_resolves_to_default(self, tmp_path, doc_text):
        from hscc_daemon import report_audit as ra
        f = self._write(tmp_path / "ra.json", doc_text)
        assert ra.load_config(f) == 3


# ── counter persistence ───────────────────────────────────────────────

class TestPersistence:
    def test_round_trip_across_process_boundaries(self, tmp_path):
        # Same-process write→read is only half the contract: the counters
        # are read by the NEXT `hscc status` run, a fresh process. Prove it
        # through a real subprocess with only PYTHONPATH pointing home.
        import subprocess
        import sys
        from hscc_daemon import report_audit as ra
        target = tmp_path / "counters.json"
        assert ra.save_counters(
            {"nas": {"misses": 2, "since": "s", "reason": "r"}},
            path=str(target)) is True
        repo = os.path.dirname(os.path.dirname(
            os.path.dirname(os.path.abspath(ra.__file__))))
        probe = (
            "import json,sys;"
            "sys.path.insert(0, %r);"
            "from hscc_daemon import report_audit;"
            "print(json.dumps(report_audit.load_counters(sys.argv[1])))" % repo
        )
        cp = subprocess.run([sys.executable, "-B", "-c", probe, str(target)],
                            capture_output=True, text=True, timeout=60)
        assert cp.returncode == 0, cp.stderr
        assert json.loads(cp.stdout) == {
            "nas": {"misses": 2, "since": "s", "reason": "r"}}

    def test_missing_file_is_benign_empty(self, tmp_path):
        from hscc_daemon import report_audit as ra
        assert ra.load_counters(str(tmp_path / "gone.json")) == {}
        # Reads must not write (the suite's own fakebin fence dir may
        # already sit in tmp_path — everything else must be absent).
        assert [e for e in os.listdir(tmp_path) if e != "fakebin"] == []

    def test_malformed_file_is_empty_not_a_crash(self, tmp_path):
        from hscc_daemon import report_audit as ra
        f = tmp_path / "counters.json"
        f.write_text("{broken")
        assert ra.load_counters(str(f)) == {}

    def test_failed_replace_leaves_no_corpse_and_the_old_doc(self, tmp_path,
                                                             monkeypatch):
        from hscc_daemon import report_audit as ra
        target = tmp_path / "counters.json"
        assert ra.save_counters({"a": {"misses": 1}}, path=str(target))
        before = target.read_bytes()
        real_replace = os.replace

        def boom(src, dst):
            raise OSError("disk gone")
        monkeypatch.setattr(os, "replace", boom)
        assert ra.save_counters({"a": {"misses": 2}}, path=str(target)) is False
        monkeypatch.setattr(os, "replace", real_replace)
        assert target.read_bytes() == before
        assert sorted(e for e in os.listdir(tmp_path) if e != "fakebin") \
            == ["counters.json"]


# ── rows_from_checks (fleet-check adapter, wired by the follow-up card) ──

class TestChecksAdapter:
    def test_ok_none_row_is_blind_and_surface_namespaced(self):
        from hscc_daemon import report_audit as ra
        rows = ra.rows_from_checks(
            [{"name": "daemon_streams", "ok": None, "detail": "unreadable"},
             {"name": "proxy", "ok": True, "detail": "200"},
             {"name": "plugins", "ok": False, "detail": "missing"}],
            surface="fleet-check")
        by_name = {r["name"]: r for r in rows}
        assert by_name["fleet-check/daemon_streams"]["status"] == ra.UNVERIFIABLE
        assert by_name["fleet-check/proxy"]["status"] == ra.VERIFIED
        # ok=False is a SEEN failure: verified, never blind.
        assert by_name["fleet-check/plugins"]["status"] == ra.VERIFIED

    def test_verify_check_name_cannot_share_a_stream_budget(self):
        # "dgx" as a verify check and "dgx" as a stream are different
        # counter keys: one verifying cannot silently reset the other.
        from hscc_daemon import report_audit as ra
        checks_rows = ra.rows_from_checks([{"name": "dgx", "ok": True}],
                                          surface="fleet-check")
        stream_rows = [_row("dgx", ra.STALE, "t", "old")]
        counters = {"dgx": {"misses": 2, "since": "t", "reason": "old"}}
        findings, counters_next = ra.evaluate(checks_rows, counters,
                                              threshold=3, now=NOW)
        assert counters_next["dgx"]["misses"] == 2  # untouched by the check
        findings, counters_next = ra.evaluate(stream_rows, counters_next,
                                              threshold=3, now=NOW)
        assert len(findings) == 1  # the stream's own budget still matures


# ── the `hscc status` surface ─────────────────────────────────────────

class TestStatusSurface:
    """cmd_status() gains the named findings — and only after N passes."""

    @staticmethod
    def _run(monkeypatch, tmp_path):
        from hscc_daemon import cli, daemon_ops
        from hscc_daemon import state as state_mod
        state_dir = tmp_path / "hscc" / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(state_mod, "STATE_DIR", str(state_dir))
        monkeypatch.setattr(daemon_ops, "PID_FILE", str(tmp_path / "pid"))
        monkeypatch.setattr(
            daemon_ops, "daemon_liveness",
            lambda: {"pid": None, "pid_file_present": False, "alive": False,
                     "last_heartbeat": None, "heartbeat_present": False,
                     "stale": True, "state": "pid-gone"})
        f = io.StringIO()
        with redirect_stdout(f):
            cli.cmd_status()
        return f.getvalue()

    @staticmethod
    def _cycle():
        """One DAEMON-CYCLE audit pass — the counting/persisting act.

        SEND-BACK 1061 (RT-1c's logical end): a status render is an
        OBSERVER — evaluate in memory, render, discard. The ledger's
        only writer is ``report_audit.persist_pass`` (daemon loop's
        cadence thread); a test that wants a count to ADVANCE runs a
        cycle, a test that wants a finding to RENDER reads.
        """
        from hscc_daemon import report_audit as ra
        from hscc_daemon import state as state_mod
        assert ra.persist_pass(state_mod.read_all_states()) is True

    @staticmethod
    def _seed(tmp_path, stream, doc):
        state_dir = tmp_path / "hscc" / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / f"{stream}.json").write_text(json.dumps(doc))

    @staticmethod
    def _hours_ago(hours):
        """Wall-clock-relative stamp — this case class answers to the
        process clock end to end (see the fixture-clock header)."""
        return (datetime.now(timezone.utc)
                - timedelta(hours=hours)).isoformat()[:19]

    @staticmethod
    def _backdate_last_counted():
        """Simulate a daemon-cycle-plus of wall-clock passage between
        status reads (RT-1c count law: a same-stamp blind row advances at
        most once per cadence cycle). Every cadence interval is ≤ 24h."""
        from hscc_daemon import report_audit as ra
        counters = ra.load_counters()
        back = (datetime.now(timezone.utc)
                - timedelta(hours=24)).isoformat()
        for entry in counters.values():
            if isinstance(entry, dict) and "last_counted" in entry:
                entry["last_counted"] = back
        assert ra.save_counters(counters) is True

    def test_same_stamp_rereads_never_name_it(self, monkeypatch, tmp_path):
        # RT-1c count law, direction (a): a stale row is ONE blind
        # observation no matter how often the surface re-renders it —
        # three quick reads of the same stamp are one count, not three.
        # (The counting direction — three blind daemon cycles naming it
        # — is pinned in test_report_audit_per_stamp_count_t_f6a159f8.py.)
        fresh = datetime.now(timezone.utc).isoformat()
        stale = self._hours_ago(48)
        from hscc_daemon.daemon_ops import PERIODIC_INTERVALS
        for name in PERIODIC_INTERVALS:
            self._seed(tmp_path, name, {"timestamp": fresh, "ok": True})
        self._seed(tmp_path, "nas", {"timestamp": stale, "ok": True})

        from hscc_daemon import report_audit as ra
        self._cycle()                      # one daemon pass: count 1
        for i in range(3):
            out = self._run(monkeypatch, tmp_path)
            assert "has not verified anything" not in out, f"read {i + 1}"
        # 1061: the three renders wrote NOTHING — the persisted count is
        # still what the one cycle left (a per-call writer would show 4).
        assert ra.load_counters()["nas"]["misses"] == 1

    def test_reset_on_verify_clears_the_finding(self, monkeypatch, tmp_path):
        from hscc_daemon.daemon_ops import PERIODIC_INTERVALS
        fresh = datetime.now(timezone.utc).isoformat()
        for name in PERIODIC_INTERVALS:
            self._seed(tmp_path, name, {"timestamp": fresh, "ok": True})
        self._seed(tmp_path, "nas",
                   {"timestamp": self._hours_ago(48), "ok": True})
        self._cycle()                             # count 1
        self._backdate_last_counted()
        self._cycle()                             # count 2
        self._backdate_last_counted()
        self._cycle()                             # count 3 = N (persisted)
        out = self._run(monkeypatch, tmp_path)    # a render NAMES it
        assert "row nas has not verified anything" in out
        # nas comes back healthy and fresh — a full reset. reset-on-verify
        # is a WRITER act now (1061): the cycle DELETES the entry, a
        # render alone never would.
        self._seed(tmp_path, "nas",
                   {
            "timestamp": datetime.now(timezone.utc).isoformat(), "ok": True})
        for _ in range(3):
            self._backdate_last_counted()
            self._cycle()
            out = self._run(monkeypatch, tmp_path)
            assert "row nas" not in out

    def test_never_stamped_rows_are_named_too(self, monkeypatch, tmp_path):
        # No state at all: the stamp identity can never change, so the
        # cadence-cycle gate is what matures these rows (RT-1c). Quick
        # renders never count (1061 — they are observers); spaced
        # daemon cycles carry the count to N=3.
        import re
        self._cycle()                             # count 1
        for _ in range(2):
            # quick RENDERS: no re-count, no write, no name.
            out = self._run(monkeypatch, tmp_path)
            assert "has not verified anything" not in out
        self._backdate_last_counted()
        self._cycle()                             # count 2 — below N
        out = self._run(monkeypatch, tmp_path)
        assert "has not verified anything" not in out
        self._backdate_last_counted()             # count 3 = N
        self._cycle()
        out = self._run(monkeypatch, tmp_path)
        assert "No state data yet" in out
        # Rich wraps at the console width — tolerate a word break anywhere
        # inside the long reason.
        assert re.search(
            r"since never: no stamp\s+has\s+ever\s+been\s+written", out)

    def test_a_render_never_reaches_the_writer(self, monkeypatch, tmp_path):
        """1061 structural pin: the status surface may not call
        save_counters AT ALL. The writer is armed to self-refuse — any
        future re-add of a persist into the render path reddens here
        even though a write would land harmlessly inside the seal."""
        from hscc_daemon import report_audit as ra

        def _no_write(*a, **k):
            raise AssertionError(
                "an observer render must never save the audit ledger")
        monkeypatch.setattr(ra, "save_counters", _no_write)
        self._seed(tmp_path, "nas",
                   {"timestamp": self._hours_ago(48), "ok": True})
        out = self._run(monkeypatch, tmp_path)   # renders clean, never saves
        assert "self-audit" not in out

    def test_persist_pass_is_the_writer(self, monkeypatch, tmp_path):
        """The save, pinned at its NEW home: a daemon-cycle pass
        advances the persisted count, lands at the sealed
        COUNTERS_PATH, and the matured finding then renders from the
        ledger through the UNCHANGED render path."""
        from hscc_daemon import report_audit as ra
        self._seed(tmp_path, "nas",
                   {"timestamp": self._hours_ago(48), "ok": True})
        self._cycle()
        assert ra.load_counters()["nas"]["misses"] == 1
        assert os.path.isfile(str(ra.COUNTERS_PATH)), \
            "persist_pass must write the sealed-default ledger path"

    def test_config_lowers_n(self, monkeypatch, tmp_path):
        cfg = tmp_path / "hscc" / "report-audit.json"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text('{"threshold_runs": 1}')
        self._run(monkeypatch, tmp_path)  # pass 1 names it at N=1
        # (no fresh seeds — nothing was seeded at all: rows never-stamped)
        out = self._run(monkeypatch, tmp_path)
        assert "row dgx has not verified anything" in out

    def test_broken_audit_names_itself_not_silence(self, monkeypatch,
                                                  tmp_path):
        # The reporting-truth inversion: a self-audit that cannot run must
        # SAY so — silence here is the defect this family kills.
        from hscc_daemon import cli
        from hscc_daemon import report_audit as ra
        monkeypatch.setattr(ra, "load_counters",
                            lambda *a, **k: (_ for _ in ()).throw(
                                OSError("ledger unreadable")))
        console = cli._console()
        f = io.StringIO()
        with redirect_stdout(f):
            cli._print_self_audit(console, {})
        assert "self-audit unavailable" in f.getvalue()
        assert "ledger unreadable" in f.getvalue()
