"""RT-1c (t_f6a159f8): the blind counters advance ONCE PER NEW STAMP (or per
elapsed daemon cycle) — never once per CALL.

RT-1 shipped counting one miss per ``hscc status`` invocation, so three
quick reads of the SAME blind state tripped ``threshold_runs=3`` and
manufactured a finding out of reading speed. The corrected law:

* a blind row increments only when its observed stamp CHANGES (the daemon
  ran again and stayed blind — a real new pass), or when a full daemon
  cycle (the row's cadence interval; 600 s floor for rows without one)
  has elapsed since the last increment (covers never-stamped rows, whose
  stamp identity can never change);
* the increment persists the last-counted stamp + time in the ledger;
* a matured finding is RENDERED on every pass regardless of whether the
  count advanced — an unread status cannot hide one (a 4th quick re-read
  of a row already at N still shows the line).

Both directions are pinned, core (pure ``now=``) and surface (wall
clock, through ``cli.cmd_status``):
(a) 3 reads of the SAME stamp  = 1 count, no finding;
(b) 3 blind daemon cycles      = 3 counts, the finding fires.

fixture-clock: two explicitly-stated clocks, one per case class, never
mixed inside a case. (1) The pure core cases take an explicit ``now=NOW``
(2026-12-21T12:00:00Z) literal and derive every row stamp from it — no
wall clock is read at all, so they are shift-invariant. (2) The
``hscc status`` surface cases run on the PROCESS WALL CLOCK end to end:
every seed (fresh AND blind) and every ledger back-date is computed
relative to ``datetime.now()``, and the rendered audit defaults its own
``now`` to the same wall clock — so the wall shift moves seeds, ledger
and judgement together (the fixed-instant two-clock bug the rule exists
to catch, per the t_ed416771 single-clock law).
"""
import io
import json
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone

NOW = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)


def _ts(seconds_ago):
    return (NOW - timedelta(seconds=seconds_ago)).isoformat()


def _blind(seconds_ago):
    """A daemon stamp the check could not resolve: fresh ts, ok=None."""
    return {"timestamp": _ts(seconds_ago), "ok": None,
            "reason": "probe returned nothing"}


def _nas_rows(states):
    from hscc_daemon import report_audit as ra
    return ra.rows_from_states(states, now=NOW, intervals={"nas": 900})


def _misses(counters, name="nas"):
    return counters[name]["misses"]


# ── core: counting law (pure clock) ───────────────────────────────────

class TestCountOncePerStamp:
    def test_three_reads_of_the_same_stamp_count_once(self):
        """Direction (a): 3 quick evaluate calls over ONE blind stamp.

        Old law: misses 3 at threshold 3 → a manufactured finding.
        New law: 1 count, nothing named.
        """
        from hscc_daemon import report_audit as ra
        rows = _nas_rows({"nas": _blind(100)})
        counters = {}
        for now in (NOW, NOW + timedelta(seconds=5), NOW + timedelta(seconds=10)):
            findings, counters = ra.evaluate(rows, counters, threshold=3,
                                             now=now)
        assert _misses(counters) == 1
        assert findings == []
        assert counters["nas"]["stamp"] == _ts(100)[:19]

    def test_three_new_blind_cycles_name_it(self):
        """Direction (b): three distinct stamps = three counted passes."""
        from hscc_daemon import report_audit as ra
        counters = {}
        for secs_ago in (200, 100, 20):
            rows = _nas_rows({"nas": _blind(secs_ago)})
            findings, counters = ra.evaluate(rows, counters, threshold=3,
                                             now=NOW)
        assert _misses(counters) == 3
        assert len(findings) == 1
        assert "row nas has not verified anything since" in findings[0]["text"]

    def test_matured_finding_renders_on_a_same_stamp_reread(self):
        """(b) completes the pair with (a): a 4th quick re-read does NOT
        re-count, yet the matured finding is still shown — an unread
        status cannot hide one, and a fast one cannot fake one."""
        from hscc_daemon import report_audit as ra
        counters = {}
        for secs_ago in (200, 100, 20):
            _, counters = ra.evaluate(_nas_rows({"nas": _blind(secs_ago)}),
                                      counters, threshold=3, now=NOW)
        findings, counters = ra.evaluate(_nas_rows({"nas": _blind(20)}),
                                         counters, threshold=3, now=NOW)
        assert len(findings) == 1
        assert _misses(counters) == 3  # the re-read did NOT tick it

    def test_stampless_row_advances_per_elapsed_cycle_only(self):
        """No stamp exists, so identity can never change — the cycle
        gate is what lets a never-stamped row mature, one cycle per
        increment, never faster."""
        from hscc_daemon import report_audit as ra
        rows = _nas_rows({})  # nas absent entirely → UNCHECKED, cycle 900
        _, counters = ra.evaluate(rows, {}, threshold=3, now=NOW)
        assert _misses(counters) == 1
        # +895s: still inside the SAME cycle of the last increment.
        findings, counters = ra.evaluate(rows, counters, threshold=3,
                                         now=NOW + timedelta(seconds=895))
        assert _misses(counters) == 1 and findings == []
        # +1790s from the FIRST increment (≥ one 900 s cycle since it).
        findings, counters = ra.evaluate(rows, counters, threshold=3,
                                         now=NOW + timedelta(seconds=1790))
        assert _misses(counters) == 2 and findings == []
        findings, counters = ra.evaluate(rows, counters, threshold=3,
                                         now=NOW + timedelta(seconds=2690))
        assert _misses(counters) == 3
        assert len(findings) == 1

    def test_rows_carry_their_cycle_from_the_cadence_map(self):
        from hscc_daemon import report_audit as ra
        row = _nas_rows({"nas": _blind(100)})[0]
        assert row["cycle_s"] == 900
        lone = ra.classify(_blind(100), stream="x", now=NOW)
        assert lone["cycle_s"] is None  # caller-supplied, classify default

    def test_legacy_entries_converge_then_gate(self):
        """An entry written by the OLD code has no stamp/last_counted.
        It may count at most ONE more time after the upgrade (then the
        keys pin and quick re-reads stop counting) — never the 2 it
        would earn under the un-gated law."""
        from hscc_daemon import report_audit as ra
        counters = {"nas": {"misses": 2, "since": "2026-12-21T10:00:00",
                            "reason": "old"}}
        rows = _nas_rows({"nas": _blind(100)})
        for now in (NOW, NOW + timedelta(seconds=5), NOW + timedelta(seconds=10)):
            findings, counters = ra.evaluate(rows, counters, threshold=3,
                                             now=now)
        assert _misses(counters) == 3  # 2 + exactly one
        assert len(findings) == 1      # matured, and still rendered


# ── surface: hscc status (wall clock) ─────────────────────────────────

class TestStatusSurface:
    """The reviewer's complaint was exactly a surface symptom: three
    quick ``hscc status`` reads of an unchanged fleet must not name a
    row; three blind daemon cycles must."""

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
        """One DAEMON-CYCLE audit pass — the counting act.

        SEND-BACK 1061 (RT-1c taken to its logical end): a status
        render is an OBSERVER — it evaluates in memory and never
        persists. The ledger's only writer is
        ``report_audit.persist_pass``, which the daemon loop runs on a
        cadence; a test that wants a COUNT to advance runs a cycle.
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
    def _wall(seconds_ago):
        return (datetime.now(timezone.utc)
                - timedelta(seconds=seconds_ago)).isoformat()

    @staticmethod
    def _nas_misses():
        from hscc_daemon import report_audit as ra
        return ra.load_counters()["nas"]["misses"]

    @staticmethod
    def _backdate_last_counted():
        """Simulate wall-clock passage between status reads: the ledger
        remembers WHEN it last counted, so pulling that back 24h (every
        cadence interval is ≤ 24h) is a read spaced a daemon-cycle-plus
        after the previous one."""
        from hscc_daemon import report_audit as ra
        counters = ra.load_counters()
        back = (datetime.now(timezone.utc)
                - timedelta(hours=24)).isoformat()
        for entry in counters.values():
            if isinstance(entry, dict) and "last_counted" in entry:
                entry["last_counted"] = back
        assert ra.save_counters(counters) is True

    def _seed_all_fresh_but_nas_blind(self, tmp_path, seconds_ago):
        from hscc_daemon.daemon_ops import PERIODIC_INTERVALS
        fresh = self._wall(5)
        for name in PERIODIC_INTERVALS:
            self._seed(tmp_path, name, {"timestamp": fresh, "ok": True})
        self._seed(tmp_path, "nas", {"timestamp": self._wall(seconds_ago),
                                     "ok": None,
                                     "reason": "probe returned nothing"})

    def test_three_quick_reads_of_one_stamp_never_name(self, monkeypatch,
                                                       tmp_path):
        self._seed_all_fresh_but_nas_blind(tmp_path, 30)
        self._cycle()  # the ONE count is a daemon-cycle act (1061)
        for _ in range(3):
            out = self._run(monkeypatch, tmp_path)
            assert "has not verified anything" not in out
        # Three READS after one cycle: still ONE count — a render
        # neither advances nor persists (the pre-1061 per-call counting
        # would show 3 here; a stray write inside the render, more).
        assert self._nas_misses() == 1

    def test_three_blind_cycles_name_it(self, monkeypatch, tmp_path):
        # Each blind daemon cycle re-stamps nas with a fresh blind stamp.
        # 1061: the COUNT is a cycle act (persist_pass); the render only
        # reads the ledger and shows what has matured in it.
        self._seed_all_fresh_but_nas_blind(tmp_path, 30)
        self._cycle()
        out = self._run(monkeypatch, tmp_path)
        assert "has not verified anything" not in out
        self._seed(tmp_path, "nas",
                   {"timestamp": self._wall(20), "ok": None,
                    "reason": "probe returned nothing"})
        self._cycle()
        out = self._run(monkeypatch, tmp_path)
        assert "has not verified anything" not in out
        self._seed(tmp_path, "nas",
                   {"timestamp": self._wall(10), "ok": None,
                    "reason": "probe returned nothing"})
        self._cycle()
        out = self._run(monkeypatch, tmp_path)
        assert "row nas has not verified anything" in out
        assert out.count("! row ") == 1

    def test_stale_row_needs_a_full_cycle_between_counts(self, monkeypatch,
                                                         tmp_path):
        # Stale = a frozen 48h-old stamp: identity NEVER changes, so
        # only the cycle gate may advance it — two quick reads stay at
        # 1 count, spaced reads mature it.
        from hscc_daemon.daemon_ops import PERIODIC_INTERVALS
        fresh = self._wall(5)
        for name in PERIODIC_INTERVALS:
            self._seed(tmp_path, name, {"timestamp": fresh, "ok": True})
        self._seed(tmp_path, "nas", {"timestamp": self._wall(48 * 3600),
                                     "ok": True})
        self._cycle()                            # count 1 — a CYCLE act
        assert self._nas_misses() == 1
        out = self._run(monkeypatch, tmp_path)   # a render: no re-count,
        assert self._nas_misses() == 1           #   no write (1061)
        assert "has not verified anything" not in out
        self._backdate_last_counted()
        self._cycle()                            # count 2 (spaced cycle)
        out = self._run(monkeypatch, tmp_path)
        assert self._nas_misses() == 2
        assert "has not verified anything" not in out
        self._backdate_last_counted()
        self._cycle()                            # count 3 = N
        out = self._run(monkeypatch, tmp_path)
        assert self._nas_misses() == 3
        assert "row nas has not verified anything" in out

    def test_matured_finding_survives_quick_rereads(self, monkeypatch,
                                                    tmp_path):
        """Render-always at threshold: after 3 blind cycles name nas, a
        4th quick read neither re-counts nor hides the line."""
        self._seed_all_fresh_but_nas_blind(tmp_path, 30)
        self._cycle()
        for secs in (20, 10):
            self._seed(tmp_path, "nas",
                       {
                "timestamp": self._wall(secs), "ok": None,
                "reason": "probe returned nothing"})
            self._cycle()
        assert self._nas_misses() == 3
        out = self._run(monkeypatch, tmp_path)  # no re-seed: quick reread
        assert "row nas has not verified anything" in out
        assert self._nas_misses() == 3          # the reread wrote nothing
