"""RT-1b fleet-check self-audit surface (t_7c31ea22): blind checks get NAMED.

RT-1 shipped the core and the ``hscc status`` surface; this file wires and
pins the SECOND surface — ``hscc verify`` (``_handle_verify``) — feeding
verify's native per-check dicts through ``report_audit.rows_from_checks``
(surface ``verify``) + ``evaluate`` at the render point.

Pins, per this card's GATE and the SEND-BACK 1061 law: the N-threshold,
the naming, and the SURFACE-LOCAL invariants — surface-namespaced
budgets, a --json stdout that stays an exact raw dump while the render
writes NOTHING, the broken-audit-must-name-itself law in both render
modes, and exit-code neutrality (a blind check is a warn line, never a
new red verdict).

SEND-BACK 1061 (RT-1c's logical end): ``hscc verify`` is an OBSERVER.
It evaluates the core IN MEMORY — this battery run counts a blind row
0→1 for the render, then discards it — and never saves the ledger;
``report_audit.persist_pass`` (daemon cycle) is the only writer. Tests
that want a PERSISTED prior state seed the ledger file directly;
tests that want a fresh blind pass to NAME a finding drive
``threshold_runs=1``, which names from the in-memory count alone.

fixture-clock: every case here runs on the PROCESS WALL CLOCK end to
end — the handler never passes an explicit ``now``, the core defaults it
to ``datetime.now()``, and every ledger backdate is written relative to
the same wall clock, so the suite's wall shift (wallclock_shift, ±400d)
moves seeds and judgement together. No fixed clock instants in this
file — that is the two-clock bug the single-clock rule exists to catch.
"""
import io
import json
import os
import re
import sys
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone

import pytest


@pytest.fixture(autouse=True)
def _sealed_root_exists():
    """A real machine ALWAYS has ~/.hscc before any hscc command runs;
    the conftest seal redirects the paths but a fresh pytest tmp does
    not create the root. Create it so these cases exercise the PERSIST
    path, not a phantom fresh-machine failure (the RT-1c
    mkstemp-in-try fix pins the missing-dir shape separately, in
    TestLedgerWriteContract)."""
    from hscc_daemon import report_audit as ra
    os.makedirs(os.path.dirname(str(ra.COUNTERS_PATH)), exist_ok=True)


def _flat(text):
    """Collapse whitespace — Rich wraps long cells/findings at the
    console width, so pin substrings, not line layout."""
    return re.sub(r"\s+", " ", text)


def _run_verify(monkeypatch, checks, argv_tail=()):
    """Drive the REAL _handle_verify with verify.run_all patched.

    Returns (stdout, stderr, exit_code). Mirrors the established
    test_unified_cli pattern (test_verify_failure_prints_next_step):
    everything below the fake battery is the shipping code path, audit
    included.
    """
    from hscc_daemon import hscc as hscc_mod
    from hscc_daemon import verify as verify_mod

    fake = {
        "checks": checks,
        "ok": all(c.get("ok") is not False for c in checks),
        "unverified": [c["name"] for c in checks if c.get("ok") is None],
    }
    monkeypatch.setattr(verify_mod, "run_all", lambda **kw: fake)
    monkeypatch.setattr(sys, "argv", ["hscc", "verify", *argv_tail])
    out, err = io.StringIO(), io.StringIO()
    rc = None
    with redirect_stdout(out), redirect_stderr(err):
        try:
            hscc_mod._handle_verify()
        except SystemExit as exc:
            rc = exc.code
    return out.getvalue(), err.getvalue(), rc


def _seed_entry(name, misses, reason="blind pass", since="never"):
    """Seed the PERSISTED ledger exactly as a writer would leave it.

    1061: the verify surface never writes the ledger, so render tests
    seed the file directly. ``last_counted`` sits 24 h back — an
    identity-frozen verify row gates at _DEFAULT_CYCLE_S (600 s), so a
    blind pass on top of the entry also COUNTS it once in memory
    (rows_from_checks rows carry no stamp; verify rows are always
    identity-frozen).
    """
    from hscc_daemon import report_audit as ra
    counters = ra.load_counters()
    counters[name] = {"misses": misses, "since": since, "reason": reason,
                      "stamp": None,
                      "last_counted": (datetime.now(timezone.utc)
                                       - timedelta(hours=24)).isoformat()}
    assert ra.save_counters(counters) is True


def _set_threshold(n):
    from hscc_daemon import report_audit as ra
    path = str(ra.CONFIG_PATH)          # module stores it as str;
    os.makedirs(os.path.dirname(path), exist_ok=True)   # conftest may seal
    with open(path, "w") as f:                            # it either way
        f.write(json.dumps({"threshold_runs": n}))


class TestFleetCheckSurface:
    def test_blind_check_named_only_at_the_threshold(self, monkeypatch):
        # Default N=3. A fresh blind battery run counts 0→1 IN MEMORY
        # and stays silent — one observer pass never names (1061). The
        # finding fires when this pass COUNTS a row a prior writer left
        # at N-1: 2 persisted + 1 this pass = 3, named on the render.
        checks = [{"name": "daemon_streams", "ok": None,
                   "detail": "state dir unreadable"}]
        out, _, rc = _run_verify(monkeypatch, checks)
        assert "has not verified anything" not in out
        _seed_entry("verify/daemon_streams", 2,
                    reason="state dir unreadable")
        out, _, rc3 = _run_verify(monkeypatch, checks)
        assert ("row verify/daemon_streams has not verified anything "
                "since never: state dir unreadable") in _flat(out)
        # Exit-code neutrality: an unverified battery passes (exit 0)
        # before AND after the finding matures — the audit never reddens
        # a surface whose own verdict says "could not check".
        assert rc == 0 and rc3 == 0
        # 1061: neither pass wrote — the file still says what was seeded.
        from hscc_daemon import report_audit as ra
        assert ra.load_counters()["verify/daemon_streams"]["misses"] == 2

    def test_config_threshold_lowers_n(self, monkeypatch):
        _set_threshold(1)
        out, _, _ = _run_verify(monkeypatch, [
            {"name": "proxy_watchdog", "ok": None, "detail": "no log"}])
        assert ("row verify/proxy_watchdog has not verified anything "
                "since never: no log") in _flat(out)

    def test_non_verdict_ok_is_blind_too(self, monkeypatch):
        # The check's OWN detail is the finding reason when it left one
        # (rows_from_checks law); without one, the vocabulary names it.
        _set_threshold(1)
        out, _, rc = _run_verify(monkeypatch, [
            {"name": "weird", "ok": "yes", "detail": "junk verdict"},
            {"name": "weird2", "ok": "yes"},
        ])
        flat = _flat(out)
        assert ("row verify/weird has not verified anything since never: "
                "junk verdict") in flat
        assert ("row verify/weird2 has not verified anything since never: "
                "ok='yes' is not a recognised verdict") in flat
        assert rc == 0  # non-verdict is blind, not failed

    def test_seen_failure_is_verified_never_blind(self, monkeypatch):
        # ok=False is VERIFIED: it saw a failing thing. That is a normal
        # red (exit 1, ✗ row), never a self-audit finding.
        _set_threshold(1)
        out, _, rc = _run_verify(monkeypatch, [
            {"name": "api_routes", "ok": False, "detail": "POST /chat 404"}])
        assert rc == 1
        assert "has not verified anything" not in out
        from hscc_daemon import report_audit as ra
        assert "verify/api_routes" not in ra.load_counters()

    def test_observer_reads_never_touch_the_persisted_budget(
            self, monkeypatch):
        # 1061: reset-on-verify is a WRITER act; an observer can neither
        # reset nor advance what is on disk. N=2 with a persisted 1:
        # a VERIFIED pass resets only in memory — the entry survives —
        # and a blind pass counts 1→2 IN MEMORY and NAMES, while the
        # file still says 1.
        _set_threshold(2)
        _seed_entry("verify/waker_panes", 1, reason="no panes")
        out, _, _ = _run_verify(monkeypatch,
                                [{"name": "waker_panes", "ok": True,
                                  "detail": "panes up"}])
        assert "has not verified anything" not in out
        from hscc_daemon import report_audit as ra
        assert ra.load_counters()["verify/waker_panes"]["misses"] == 1
        out, _, _ = _run_verify(monkeypatch,
                                [{"name": "waker_panes", "ok": None,
                                  "detail": "no panes"}])
        assert "row verify/waker_panes has not verified anything" in _flat(out)
        assert ra.load_counters()["verify/waker_panes"]["misses"] == 1

    def test_check_cannot_share_a_daemon_stream_budget(self, monkeypatch):
        # A verify check named "proxy" and the daemon stream "proxy" are
        # DIFFERENT rows in the one shared ledger: a matured stream
        # entry neither renders on this surface (the battery only
        # adjudicates its own rows) nor feeds a verify check.
        _set_threshold(3)
        from hscc_daemon import report_audit as ra
        _seed_entry("proxy", 3, reason="stream blind")
        out, _, _ = _run_verify(monkeypatch, [
            {"name": "proxy", "ok": None, "detail": "no route"}])
        counters = ra.load_counters()
        assert counters["proxy"]["misses"] == 3        # stream row untouched
        assert "verify/proxy" not in counters          # nothing written here
        assert "row proxy has not verified anything" not in out
        assert ("row verify/proxy has not verified anything"
                " " in out) is False                    # fresh 0→1 < N=3

    def test_json_mode_is_raw_and_writes_no_ledger(self, monkeypatch):
        # 1061: the machine view is an EXACT raw dump AND a sealed-home
        # promise — a --json render that never persisted would still be
        # indistinguishable if it wrote, so pin the ABSENT file.
        checks = [{"name": "drift_heal_loop", "ok": None, "detail": "off"}]
        out, err, rc = _run_verify(monkeypatch, checks, argv_tail=["--json"])
        parsed = json.loads(out)          # stdout PARSES — nothing else on it
        assert parsed["checks"] == checks
        assert "has not verified anything" not in out
        assert "self-audit" not in out
        assert rc == 0
        from hscc_daemon import report_audit as ra
        assert ra.load_counters() == {}   # a render leaves NO ledger at all

    def test_clean_battery_renders_no_audit_lines(self, monkeypatch):
        _set_threshold(1)
        out, _, rc = _run_verify(monkeypatch, [
            {"name": "plugins", "ok": True, "detail": "ok"},
            {"name": "proxy", "ok": True, "detail": "port answering"}])
        assert "self-audit" not in out
        assert "has not verified anything" not in out
        assert "All checks passed" in out
        assert rc == 0
        from hscc_daemon import report_audit as ra
        assert ra.load_counters() == {}   # nothing blind, nothing written

    def test_chat_check_feeds_the_audit(self, monkeypatch):
        # --chat appends a real check dict to the battery BEFORE the
        # audit sees it: its blind pass counts on this surface too.
        from hscc_daemon import verify as verify_mod
        _set_threshold(1)
        monkeypatch.setattr(
            verify_mod, "run_chat_roundtrip",
            lambda: {"name": "chat_roundtrip", "ok": None,
                     "detail": "gateway never answered"})
        out, _, _ = _run_verify(monkeypatch,
                                [{"name": "plugins", "ok": True,
                                  "detail": "ok"}],
                                argv_tail=["--chat"])
        assert ("row verify/chat_roundtrip has not verified anything "
                "since never: gateway never answered") in _flat(out)


class TestBrokenAuditNamesItself:
    """RT-1 law, applied here: a self-audit that cannot run must SAY so,
    in both render modes, and the surface it decorates must still render
    exactly as before."""

    def test_human_view_names_the_failure(self, monkeypatch):
        from hscc_daemon import report_audit as ra
        monkeypatch.setattr(ra, "load_counters",
                            lambda *a, **k: (_ for _ in ()).throw(
                                OSError("ledger unreadable")))
        out, _, rc = _run_verify(monkeypatch, [
            {"name": "plugins", "ok": True, "detail": "ok"}])
        assert "self-audit unavailable" in _flat(out)
        assert "ledger unreadable" in _flat(out)
        assert "All checks passed" in out   # surface itself unaffected
        assert rc == 0

    def test_json_view_names_the_failure_on_stderr_only(self, monkeypatch):
        from hscc_daemon import report_audit as ra
        monkeypatch.setattr(ra, "evaluate",
                            lambda *a, **k: (_ for _ in ()).throw(
                                RuntimeError("core exploded")))
        out, err, rc = _run_verify(monkeypatch, [
            {"name": "plugins", "ok": True, "detail": "ok"}],
            argv_tail=["--json"])
        json.loads(out)                     # machine view STILL raw
        assert "self-audit unavailable" in err
        assert "core exploded" in err
        assert "self-audit" not in out
        assert rc == 0

    def test_a_render_never_reaches_the_writer(self, monkeypatch):
        # 1061 (RT-1c's logical end): a save_counters reachable from a
        # verify render is now a DEFECT, not a warn line — the old
        # persist-failure warn retired with the write. Stub the writer
        # to BITE: any touch from the render fails this test outright,
        # and a matured finding still renders from the in-memory count.
        _set_threshold(1)
        from hscc_daemon import report_audit as ra

        def _no_write(*a, **k):
            raise AssertionError(
                "a verify render reached the ledger writer")

        monkeypatch.setattr(ra, "save_counters", _no_write)
        out, _, rc = _run_verify(monkeypatch, [
            {"name": "streams", "ok": None, "detail": "gone"}])
        assert "row verify/streams has not verified anything" in _flat(out)
        assert "self-audit" not in _flat(out)   # the audit worked: no warn
        assert rc == 0


class TestLedgerWriteContract:
    """The core's persistence contract, pinned at the missing-dir edge
    RT-1b hit wiring this surface: save_counters SWALLOWS OSError and
    returns False — it never raises, not even before the tmp file
    exists (mkstemp on an absent parent). 1061 moved the save off this
    surface entirely — the writer left is the daemon's persist_pass,
    and its loop names a False return on its own log; a raised
    exception there would surface mislabelled."""

    def test_missing_parent_directory_returns_false_not_crash(self,
                                                               tmp_path):
        from hscc_daemon import report_audit as ra
        ghost = tmp_path / "no" / "such" / "dirs" / "counters.json"
        assert ra.save_counters({"x": {"misses": 1}}, path=str(ghost)) \
            is False
        assert ra.load_counters(path=str(ghost)) == {}

    def test_no_leftover_tmp_on_missing_parent(self, tmp_path):
        # The False path must leave no corpse next to the (absent) file,
        # mirroring the established failed-replace pin in
        # test_report_audit_t_b6345dfc.py.
        from hscc_daemon import report_audit as ra
        parent = tmp_path / "gone"
        ghost = parent / "counters.json"
        assert ra.save_counters({}, path=str(ghost)) is False
        assert not parent.exists()
