"""RT-1b fleet-check self-audit surface (t_7c31ea22): blind checks get NAMED.

RT-1 shipped the core and the ``hscc status`` surface; this file wires and
pins the SECOND surface — ``hscc verify`` (``_handle_verify``) — feeding
verify's native per-check dicts through ``report_audit.rows_from_checks``
(surface ``verify``) + ``evaluate`` at the render point.

Pinned per this card's GATE: the N-threshold, the naming, and
reset-on-verify ON THIS SURFACE — plus the surface-local invariants:
surface-namespaced ledger isolation (a verify check named like a daemon
stream never shares its budget), the --json stdout staying an exact raw
dump while counters still persist, the broken-audit-must-name-itself law
in both render modes, and exit-code neutrality (a blind check is a
warn line, never a new red verdict).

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


def _backdate_last_counted():
    """A cadence-cycle-plus of real passage between verify runs.

    rows_from_checks rows have NO cadence (cycle_s=None), so the count
    law gates identity-frozen blind rows at _DEFAULT_CYCLE_S (600 s).
    Rewriting last_counted 24 h back is one spaced-out battery run —
    the same device test_report_audit_t_b6345dfc uses for the status
    surface (its rationale: every cadence interval is ≤ 24 h).
    """
    from hscc_daemon import report_audit as ra
    counters = ra.load_counters()
    back = (datetime.now(timezone.utc)
            - timedelta(hours=24)).isoformat()
    for entry in counters.values():
        if isinstance(entry, dict) and "last_counted" in entry:
            entry["last_counted"] = back
    assert ra.save_counters(counters) is True


def _set_threshold(n):
    from hscc_daemon import report_audit as ra
    path = str(ra.CONFIG_PATH)          # module stores it as str;
    os.makedirs(os.path.dirname(path), exist_ok=True)   # conftest may seal
    with open(path, "w") as f:                            # it either way
        f.write(json.dumps({"threshold_runs": n}))


class TestFleetCheckSurface:
    def test_blind_check_named_only_at_the_threshold(self, monkeypatch):
        # Default N=3: two blind battery runs stay silent (count law:
        # identity frozen, one advance per cycle — proven spaced here),
        # the third is a NAMED finding on this surface.
        checks = [{"name": "daemon_streams", "ok": None,
                   "detail": "state dir unreadable"}]
        out, _, rc = _run_verify(monkeypatch, checks)
        assert "has not verified anything" not in out
        _backdate_last_counted()
        out, _, _ = _run_verify(monkeypatch, checks)
        assert "has not verified anything" not in out
        _backdate_last_counted()
        out, _, rc3 = _run_verify(monkeypatch, checks)
        assert ("row verify/daemon_streams has not verified anything "
                "since never: state dir unreadable") in _flat(out)
        # Exit-code neutrality: an unverified battery passes (exit 0)
        # before AND after the finding matures — the audit never reddens
        # a surface whose own verdict says "could not check".
        assert rc == 0 and rc3 == 0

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

    def test_reset_on_verify_clears_the_budget(self, monkeypatch):
        # N=2: count 1 (silent) → a VERIFIED pass DELETES the entry →
        # two fresh blind cycles are needed again; a quick blind re-run
        # after the reset names nothing.
        _set_threshold(2)
        blind = [{"name": "waker_panes", "ok": None, "detail": "no panes"}]
        out, _, _ = _run_verify(monkeypatch, blind)
        assert "has not verified anything" not in out
        out, _, _ = _run_verify(monkeypatch,
                                [{"name": "waker_panes", "ok": True,
                                  "detail": "panes up"}])
        assert "has not verified anything" not in out
        from hscc_daemon import report_audit as ra
        assert "verify/waker_panes" not in ra.load_counters()
        # Re-blind: count restarts at 1 — below N=2, so silent even with
        # a fresh cycle (without the reset this pass would have named).
        _backdate_last_counted()
        out, _, _ = _run_verify(monkeypatch, blind)
        assert "has not verified anything" not in out
        _backdate_last_counted()
        out, _, _ = _run_verify(monkeypatch, blind)
        assert "row verify/waker_panes has not verified anything" in _flat(out)

    def test_check_cannot_share_a_daemon_stream_budget(self, monkeypatch):
        # A verify check named "proxy" and the daemon stream "proxy"
        # keep SEPARATE blind budgets: the surface namespace is the only
        # key the surface may advance.
        _set_threshold(3)
        from hscc_daemon import report_audit as ra
        ra.save_counters({"proxy": {"misses": 2, "since": "never",
                                    "reason": "stream blind",
                                    "stamp": None,
                                    "last_counted": datetime.now(
                                        timezone.utc).isoformat()}})
        out, _, _ = _run_verify(monkeypatch, [
            {"name": "proxy", "ok": None, "detail": "no route"}])
        counters = ra.load_counters()
        assert counters["proxy"]["misses"] == 2       # stream budget untouched
        assert counters["verify/proxy"]["misses"] == 1  # surface budget fresh
        assert "has not verified anything" not in out   # nothing matured

    def test_counters_persist_in_json_mode_stdout_stays_raw(self, monkeypatch):
        # Every battery run is an observation: the ledger advances even
        # when the human findings are not rendered — but the machine
        # view is still an EXACT raw dump of the run_all result.
        checks = [{"name": "drift_heal_loop", "ok": None, "detail": "off"}]
        out, err, rc = _run_verify(monkeypatch, checks, argv_tail=["--json"])
        parsed = json.loads(out)          # stdout PARSES — nothing else on it
        assert parsed["checks"] == checks
        assert "has not verified anything" not in out
        assert "self-audit" not in out
        assert rc == 0
        from hscc_daemon import report_audit as ra
        assert ra.load_counters()["verify/drift_heal_loop"]["misses"] == 1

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

    def test_save_failure_is_named_and_findings_still_render(
            self, monkeypatch):
        # A finding that matured but could not be persisted: BOTH get
        # said — the finding (this pass already earned it) and the
        # persistence problem (counts restart next pass).
        _set_threshold(1)
        from hscc_daemon import report_audit as ra
        monkeypatch.setattr(ra, "save_counters", lambda *a, **k: False)
        out, _, rc = _run_verify(monkeypatch, [
            {"name": "streams", "ok": None, "detail": "gone"}])
        assert "row verify/streams has not verified anything" in _flat(out)
        assert "blind-run counters could not be persisted" in _flat(out)
        assert rc == 0


class TestLedgerWriteContract:
    """The core's persistence contract, pinned at the missing-dir edge
    RT-1b hit wiring this surface: save_counters SWALLOWS OSError and
    returns False — it never raises, not even before the tmp file
    exists (mkstemp on an absent parent). The surface's render path
    depends on this: a False return names itself as a warn, a raised
    exception would have been mislabelled 'self-audit unavailable'."""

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
