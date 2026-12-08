"""RED tests for GAP-F-1 + GAP-F-2 in hscc_daemon/verify.py::check_daemon_streams,
plus the non-stream exclusions (launch records, token ledgers).

Fixtures are copied shape-for-shape from the operator's REAL ~/.hscc/state
(values redacted: IPs -> the sanctioned 10.0.0.x placeholder, token numbers
kept in shape but not in value). Everything runs under pytest's tmp_path —
the live state dir is never read or written.

Run (fail-then-pass evidence lives in the card workspace):
    .venv/pytest-writer/bin/pytest -c pytest.ini -p no:cacheprovider \
        --basetemp=<fresh> hscc_daemon/tests/test_verify.py -k SchemaTolerance
"""

import json
import os
from datetime import datetime, timedelta, timezone

import pytest


# ── live-shape fixtures (verbatim schemas from ~/.hscc/state on 2026-11-01) ──

# dgx.json: dict, ok + timestamp, no last_check.
LIVE_DGX = {
    "timestamp": None,  # filled with "now" by the helper
    "stream": "dgx",
    "ok": True,
    "details": {
        "nodes": [
            {"name": "/Users/hscc-fixture/.sparkrun-local/recipes/local-fixed/qwen3.8-flash-next-nvfp4-solo-vllm.yaml (192.0.2.1)", "ok": True},
            {"name": "/Users/hscc-fixture/.sparkrun-local/recipes/local-fixed/qwen3.8-flash-next-nvfp4-solo-vllm.yaml (192.0.2.2)", "ok": True},
        ],
    },
}

# kmon_orch_tokens.json — GAP-F-1's trigger. cards-monitor's token ledger
# (kanban_live.py:250 LEDGER_PATH) appends [unix_ts, tokens_in, tokens_out]
# triples at a top-level JSON list. Shape preserved, numbers invented.
LIVE_KMON_TOKENS = [
    [1793267614, 7173789216, 46372840],
    [1793267914, 7174001024, 46380001],
    [1793268214, 7174220033, 46391277],
]

# orch_waker.json — GAP-F-2 leg 1: the stopgap waker's own schema. No `ok`,
# no `last_check`, no `timestamp` — verify asserts NOTHING about it today.
LIVE_ORCH_WAKER = {
    "last": {"flightdeck": 3380, "hscc": 78375, "kronos": 2264},
    "pending": {},
    "sent": {"hscc": 1793518940.5806952, "kronos": 1793423751.973366},
}

# kanban_paused.json — GAP-F-2 leg 2: literally `{}` on the live box.
LIVE_KANBAN_PAUSED = {}

# reasoning_policy.json — GAP-F-2 leg 3: config snapshot, no ok, no timestamp.
LIVE_REASONING_POLICY = {
    "template": "4node-flash-next-all",
    "tiers": {"max": "xhigh", "standard": "medium", "light": "low"},
}

# The healthy daemon streams the live dir really carries.
LIVE_STREAM_NAMES = (
    "dispatcher", "engine_wedge", "gateway", "heartbeat", "idle", "local",
    "nas", "post_boot", "proxy", "triggers", "watchdog", "workers",
)


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _iso_ago(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


def _write_stream(path, name, *, age_s=0, ok=True):
    """Write one real daemon stream, stamped `age_s` seconds in the past.

    Shape-for-shape what the live dir carries: ``ok`` + ``timestamp`` +
    ``last_check`` (the reader accepts either timestamp key).
    """
    ts = _iso_ago(age_s)
    doc = {"timestamp": ts, "stream": name, "ok": ok, "message": "ok",
           "last_check": ts}
    target = os.path.join(path, f"{name}.json")
    with open(target, "w") as fh:
        json.dump(doc, fh)
    return target


def _backdate(path, seconds):
    """Push a file's mtime `seconds` into the past (records age by mtime too)."""
    past = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).timestamp()
    os.utime(path, (past, past))


def build_live_state_dir(path, *, with_ledger=True, with_ok_less=True,
                         streams=True, ledger_name="kmon_orch_tokens.json",
                         with_launch_record=True, with_policy_files=True):
    """Populate ``path`` with the exact shapes the operator's ~/.hscc/state
    holds. Returns the dir path.

    ``ledger_name`` names the token-ledger file: the KNOWN name is excluded by
    name, an unknown one exercises the GAP-F-1 crash class.

    ``with_policy_files`` writes the two NON-stream policy/config writers
    (kanban_paused.json {}, reasoning_policy.json snapshot). They sit in the
    live dir today but are excluded by name (t_a889dbee), which is why they
    moved out of ``with_ok_less``: that flag is now the GAP-F-2 group the
    check still NAMES.
    """
    os.makedirs(path, exist_ok=True)
    if streams:
        for name in LIVE_STREAM_NAMES:
            doc = {"timestamp": _now_iso(), "stream": name, "ok": True,
                   "message": "ok"}
            # half the live streams also carry last_check (dispatcher, idle,
            # post_boot, proxy, triggers, watchdog, workers, engine_wedge)
            if name in ("dispatcher", "idle", "post_boot", "proxy", "triggers",
                        "watchdog", "workers", "engine_wedge"):
                doc["last_check"] = _now_iso()
            with open(os.path.join(path, f"{name}.json"), "w") as fh:
                json.dump(doc, fh)
        # dgx carries ok+timestamp only
        dgx = dict(LIVE_DGX, timestamp=_now_iso())
        with open(os.path.join(path, "dgx.json"), "w") as fh:
            json.dump(dgx, fh)
    if with_ledger:
        with open(os.path.join(path, ledger_name), "w") as fh:
            json.dump(LIVE_KMON_TOKENS, fh)
    if with_launch_record:
        # The live proxy_launch.json: written ONCE PER PROXY START by
        # health.record_proxy_launch_argv, so it is days old on a healthy
        # fleet. argv values redacted to the sanctioned fixture home.
        record = {"argv": ["/Users/hscc-fixture/.venv/bin/sparkrun", "proxy",
                           "start", "--port", "4000"],
                  "recorded_at": _iso_ago(6 * 86400),
                  "stream": "proxy_launch",
                  "timestamp": _iso_ago(6 * 86400)}
        target = os.path.join(path, "proxy_launch.json")
        with open(target, "w") as fh:
            json.dump(record, fh)
        _backdate(target, 6 * 86400)
    if with_ok_less:
        with open(os.path.join(path, "orch_waker.json"), "w") as fh:
            json.dump(LIVE_ORCH_WAKER, fh)
    if with_policy_files:
        # t_a889dbee: both live in the dir but are excluded BY NAME upstream,
        # so a healthy fleet's row never sees them.
        with open(os.path.join(path, "kanban_paused.json"), "w") as fh:
            json.dump(LIVE_KANBAN_PAUSED, fh)
        with open(os.path.join(path, "reasoning_policy.json"), "w") as fh:
            json.dump(LIVE_REASONING_POLICY, fh)
    return path


class TestCheckDaemonStreamsSchemaTolerance:
    """GAP-F-1 (crash on non-dict state file) + GAP-F-2 (assert-nothing files
    reported healthy). See card t_9ece1a8d / audit F."""

    def test_f1_list_shaped_state_file_never_crashes(self, tmp_path):
        """GAP-F-1: a LIST-shaped state file this check has NEVER SEEN must be
        reported, not crash the whole verify table.

        (t_a3636f8f: the cards-monitor ledger's own name is now excluded
        upstream as the known non-stream file it is, so this case names an
        unknown list file — the crash class has to stay covered for the next
        writer nobody has met, and the exclusion must not become a shape rule.)
        """
        from hscc_daemon.verify import check_daemon_streams
        state_dir = build_live_state_dir(
            tmp_path / "state", with_ok_less=False,
            ledger_name="unknown_tokens.json")

        result = check_daemon_streams(state_dir=str(state_dir))  # pre-fix: AttributeError

        assert result["name"] == "daemon_streams"
        detail = result["detail"]
        assert "unknown_tokens.json" in detail
        assert "unrecognized schema" in detail
        # Per-check isolation: the crash used to kill every OTHER verify row.
        # The remaining 13 healthy streams must still have been evaluated.
        assert "checked=13" in detail

    def test_f1_non_dict_scalars_reported_not_crashed(self, tmp_path):
        """Same crash class for any non-dict JSON (a list of ints, a string,
        a bare number) — none may raise."""
        from hscc_daemon.verify import check_daemon_streams
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "weird_list.json").write_text("[1, 2, 3]")
        (state_dir / "weird_str.json").write_text('"hello"')
        (state_dir / "weird_int.json").write_text("42")
        (state_dir / "weird_null.json").write_text("null")

        result = check_daemon_streams(state_dir=str(state_dir))  # pre-fix: AttributeError

        assert result["name"] == "daemon_streams"
        for fn in ("weird_list.json", "weird_str.json", "weird_int.json",
                   "weird_null.json"):
            assert fn in result["detail"]

    def test_f1_non_dict_never_aborts_remaining_checks(self, tmp_path):
        """A stream that WOULD fail (ok=False) after the non-dict file in
        sort order must still be reported — the loop must not abort."""
        from hscc_daemon.verify import check_daemon_streams
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        # sorts before "zz_*.json"
        (state_dir / "aa_ledger.json").write_text("[[1, 2, 3]]")
        now = _now_iso()
        (state_dir / "zz_real.json").write_text(json.dumps(
            {"ok": False, "last_check": now, "timestamp": now}))

        result = check_daemon_streams(state_dir=str(state_dir))

        assert result["ok"] is False
        assert "aa_ledger.json: unrecognized schema" in result["detail"]
        assert "zz_real.json: ok=False" in result["detail"]

    def test_f2_ok_less_files_are_not_reported_healthy(self, tmp_path):
        """GAP-F-2: an ok-less dict whose name was NEVER DECLARED a non-stream
        carries no ok and no timestamp — the check asserts nothing about it,
        so it may not claim it is healthy.

        t_a889dbee narrowed this test's fixture, not its bite: the original
        live shapes (kanban_paused.json {}, reasoning_policy.json snapshot)
        are now KNOWN non-stream writers, excluded by name upstream, so the
        DECLARED names moved to the exclusion tests. What GAP-F-2 guards —
        an UNDECLARED ok-less dict holding the row UNVERIFIED — stays, via
        the still-undeclared orch_waker.json stopgap shape plus an explicit
        unknown-name case below.
        """
        from hscc_daemon.verify import check_daemon_streams
        state_dir = build_live_state_dir(
            tmp_path / "state", with_ledger=False, with_policy_files=False)

        result = check_daemon_streams(state_dir=str(state_dir))

        assert result["ok"] is None, result["detail"]
        detail = result["detail"]
        assert "orch_waker.json" in detail
        assert "not-checked" in detail
        # The 13 real streams ARE checked and healthy — say so.
        assert "checked=13" in detail

    def test_f2_an_unknown_ok_less_dict_holds_the_row_unverified(
            self, tmp_path):
        """GAP-F-2's negative control, one name off any exclusion (card
        t_a889dbee DoD): declaring THREE files non-stream must not read as
        "skip any dict without ok". ``policy_notes.json`` is an ok-less dict
        nobody has decided anything about — it holds the row UNVERIFIED and
        is named.
        """
        from hscc_daemon.verify import check_daemon_streams
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        _write_stream(str(state_dir), "gateway")
        (state_dir / "policy_notes.json").write_text(json.dumps(
            {"owner": "someone", "notes": "asserts nothing"}))

        result = check_daemon_streams(state_dir=str(state_dir))

        assert result["ok"] is None, result["detail"]
        assert "policy_notes.json: not-checked (no ok/timestamp)" in \
            result["detail"]

    def test_live_state_dir_verdict_is_never_green(self, tmp_path):
        """The exact live directory (ledger + launch record + the ok-less
        stopgap + the two policy writers + healthy streams): survive it (no
        crash) and report non-green, naming every file the check could not
        assert anything about AND was not declared a non-stream.

        t_a3636f8f split that list into KNOWN (excluded by name: the token
        ledger, the proxy's launch record) vs UNSEEN (stays NAMED).
        t_a889dbee moves two more files across the line — kanban_paused.json
        and reasoning_policy.json were the last UNSEEN ok-less files on the
        live box, and this card's decision declares them non-streams, so the
        only file left naming itself is the orch_waker.json stopgap shape.
        """
        from hscc_daemon.verify import check_daemon_streams
        state_dir = build_live_state_dir(tmp_path / "state")

        result = check_daemon_streams(state_dir=str(state_dir))

        assert result["ok"] is not True          # never "all healthy"
        assert result["ok"] is not False         # unrecognised != a fault
        assert "orch_waker.json" in result["detail"]
        # Every KNOWN non-stream is gone from the verdict entirely: neither a
        # false red (the launch record's age) nor a permanent UNVERIFIED
        # (the ledger's list shape, the pause document, the config snapshot).
        for fn in ("kmon_orch_tokens.json", "proxy_launch.json",
                   "kanban_paused.json", "reasoning_policy.json"):
            assert fn not in result["detail"]

    def test_run_all_survives_live_shaped_state_and_other_rows_report(
            self, tmp_path):
        """End-to-end: run_all with the live-shaped state dir must return
        every check row — the GAP-F-1 crash took the whole table (and rc 1
        with no JSON) with it."""
        from hscc_daemon.verify import run_all
        # Load the sibling test module's hermetic helper by PATH (not via
        # sys.path) so this test works whether pytest is invoked from the
        # repo root (scripts/run_tests.sh) or from hscc_daemon/ directly.
        import importlib.util
        _tv = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "test_verify.py")
        _spec = importlib.util.spec_from_file_location("_tv_helpers", _tv)
        assert _spec is not None and _spec.loader is not None
        _tvmod = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(_tvmod)
        _hermetic_new_checks_overrides = _tvmod._hermetic_new_checks_overrides
        assert_run_all_rows = _tvmod.assert_run_all_rows

        state_dir = build_live_state_dir(tmp_path / "state")

        result = run_all(
            state_dir=str(state_dir),
            plugins_dir=str(tmp_path / "missing-plugins"),
            config=str(tmp_path / "missing.yaml"),
            profiles_dir=str(tmp_path / "empty-profiles"),
            serving_path=str(tmp_path / "missing-serving.json"),
            **_hermetic_new_checks_overrides(tmp_path),
        )

        # Roster-based presence assertion (test_verify.EXPECTED_RUN_ALL_ROWS),
        # not a bare count: this test once hard-asserted len == 13 and the
        # combined stamp for GAP-E-2 (row 14) broke it — a count pin on a
        # table whose rows other cards legitimately add is a collision
        # generator. GAP-F-1's actual failure class — the whole table missing
        # or a row losing its shape — is what this asserts now.
        names = assert_run_all_rows(result)
        assert "daemon_streams" in names
        assert "profile_endpoints" in names
        row = [c for c in result["checks"] if c["name"] == "daemon_streams"][0]
        assert row["ok"] is not True
        # An UNKNOWN ok-less file is still named; the known ledger, excluded by
        # name upstream (t_a3636f8f), is not.
        assert "orch_waker.json" in row["detail"]


class TestCheckDaemonStreamsNonStreamExclusions:
    """t_a3636f8f — a LAUNCH RECORD and a token LEDGER are not daemon streams.

    Both false-reds were reproduced from the operator's real stream dir before
    the fix, on a fleet with nothing wrong with it:

      proxy_launch.json      dict, timestamp 2026-12-06T07:23Z (6 days old)
                             -> ``proxy_launch.json: stale (...)``     ok=False
      kmon_orch_tokens.json  list len=1864 (the ledger, 5-min samples)
                             -> ``unrecognized schema (list len=1864)`` ok=None

    A freshness window asks "did this stream refresh inside ~2 of its own
    ticks?". A record written once per proxy start has NO ticks, so it can only
    ever answer "no" — the row is red forever and the operator learns to
    ignore it. A ledger has the same problem in the other direction: it is a
    known non-stream shape, and reporting it kept the row UNVERIFIED on every
    healthy fleet while teaching nothing.

    The fix is the GAP-B-4 mechanism, not a new one: ONE exclusion set
    (``verify._non_stream_state_names()``) behind ONE predicate, already
    proven on the cron-watcher stamps.
    """

    # ── the card's green case ───────────────────────────────────────────────

    def test_launch_record_plus_ledger_plus_one_fresh_stream_is_green(
            self, tmp_path):
        """The card's DoD: old proxy_launch.json + a list-shaped
        kmon_orch_tokens.json + ONE fresh real stream -> ok=True.

        Pre-fix this reads ok=False (the record's age) with the ledger as a
        second complaint; the fresh stream alone was never enough to clear it.
        """
        from hscc_daemon.verify import check_daemon_streams
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        record = state_dir / "proxy_launch.json"
        record.write_text(json.dumps({
            "argv": ["/Users/hscc-fixture/.venv/bin/sparkrun", "proxy",
                     "start", "--port", "4000"],
            "stream": "proxy_launch",
            "timestamp": _iso_ago(6 * 86400)}))
        _backdate(str(record), 6 * 86400)
        (state_dir / "kmon_orch_tokens.json").write_text(
            json.dumps(LIVE_KMON_TOKENS))
        _write_stream(str(state_dir), "gateway")

        result = check_daemon_streams(state_dir=str(state_dir))

        assert result["ok"] is True, result["detail"]
        # The two excluded files are not counted, not checked, not named.
        assert result["detail"] == "all 1 streams healthy"
        assert "proxy_launch" not in result["detail"]
        assert "kmon_orch_tokens" not in result["detail"]

    def test_a_stale_real_stream_still_goes_red_next_to_the_exclusions(
            self, tmp_path):
        """NEGATIVE CONTROL. The exclusion must not become an amnesty: a real
        stream that stopped publishing still fails the row, in the same
        directory that holds the excluded record and ledger."""
        from hscc_daemon.verify import check_daemon_streams
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        record = state_dir / "proxy_launch.json"
        record.write_text(json.dumps({"stream": "proxy_launch",
                                      "timestamp": _iso_ago(6 * 86400)}))
        _backdate(str(record), 6 * 86400)
        (state_dir / "kmon_orch_tokens.json").write_text(
            json.dumps(LIVE_KMON_TOKENS))
        _write_stream(str(state_dir), "nas", age_s=99999)

        result = check_daemon_streams(state_dir=str(state_dir),
                                      stream_intervals={"nas": 900})

        assert result["ok"] is False, result["detail"]
        assert "nas.json: stale" in result["detail"]
        assert "proxy_launch" not in result["detail"]
        assert "kmon_orch_tokens" not in result["detail"]

    def test_a_failing_real_stream_still_goes_red_next_to_the_exclusions(
            self, tmp_path):
        """Same control for the other failure mode: an ok=False stream sits in
        the same dir as an excluded record and still reads ok=False."""
        from hscc_daemon.verify import check_daemon_streams
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "proxy_launch.json").write_text(json.dumps(
            {"stream": "proxy_launch", "timestamp": _iso_ago(6 * 86400)}))
        _write_stream(str(state_dir), "workers", ok=False)

        result = check_daemon_streams(state_dir=str(state_dir))

        assert result["ok"] is False, result["detail"]
        assert "workers.json: ok=False" in result["detail"]

    # ── the exclusion is by NAME, never by shape or prefix ──────────────────

    def test_an_unknown_list_file_is_still_reported(self, tmp_path):
        """The fix must not degrade into "skip anything list-shaped".

        A name that is NOT in the exclusion set stays GAP-F-1 territory: named,
        ``unrecognized schema``, and the row stays UNVERIFIED rather than
        silently green.
        """
        from hscc_daemon.verify import check_daemon_streams
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "some_other_ledger.json").write_text(json.dumps(
            LIVE_KMON_TOKENS))
        _write_stream(str(state_dir), "gateway")

        result = check_daemon_streams(state_dir=str(state_dir))

        assert result["ok"] is None, result["detail"]
        assert "some_other_ledger.json: unrecognized schema" in result["detail"]

    def test_an_unknown_old_record_is_still_judged(self, tmp_path):
        """And not into "skip anything that looks like a record".

        ``proxy_launch_extra.json`` has the launch record's exact shape and a
        six-day-old timestamp. One character of name is the ONLY thing that
        separates it from the excluded file, and the reader judges by name.
        """
        from hscc_daemon.verify import check_daemon_streams
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "proxy_launch_extra.json").write_text(json.dumps(
            {"stream": "proxy_launch_extra",
             "timestamp": _iso_ago(6 * 86400)}))
        _write_stream(str(state_dir), "gateway")

        result = check_daemon_streams(state_dir=str(state_dir))

        assert result["ok"] is False, result["detail"]
        assert "proxy_launch_extra.json: stale" in result["detail"]

    def test_only_excluded_files_yet_says_so_and_stays_green(self, tmp_path):
        """A dir holding NOTHING but excluded files is "no daemon stream files
        yet", green, with the exclusion counted — never 'no state files found'
        (which would read as a daemon that has never written anything)."""
        from hscc_daemon.verify import check_daemon_streams
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "proxy_launch.json").write_text(json.dumps(
            {"stream": "proxy_launch", "timestamp": _iso_ago(6 * 86400)}))
        (state_dir / "kmon_orch_tokens.json").write_text(
            json.dumps(LIVE_KMON_TOKENS))

        result = check_daemon_streams(state_dir=str(state_dir))

        assert result["ok"] is True, result["detail"]
        assert "no daemon stream files yet" in result["detail"]
        assert "2 non-stream file(s) excluded" in result["detail"]

    def test_the_current_v2_ledger_name_is_excluded_too(self, tmp_path):
        """The current key's ledger (kanban_live LEDGER_PATH) is a list too.

        Skipping only the retired name would have shipped a fix that goes red
        again the first time a monitor tick samples.
        """
        from hscc_daemon.verify import check_daemon_streams
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "kmon_orch_tokens_v2.json").write_text(json.dumps(
            [[1793267614, 7173789216, 46372840, 0]]))
        _write_stream(str(state_dir), "gateway")

        result = check_daemon_streams(state_dir=str(state_dir))

        assert result["ok"] is True, result["detail"]
        assert result["detail"] == "all 1 streams healthy"

    # ── the policy writers (t_a889dbee): declared, excluded, green ──────────

    def test_paused_policy_document_is_excluded_by_name(self, tmp_path):
        """kanban_paused.json (literal ``{}`` when nothing is paused) is a
        POLICY document, not a stream — and the pause feature is NOT
        unchecked: its liveness stream, kanban_enforce, sits in the SAME dir
        stamped fresh and is judged like any other. The card's DoD green case
        for this file.
        """
        from hscc_daemon.verify import check_daemon_streams
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "kanban_paused.json").write_text(json.dumps(
            LIVE_KANBAN_PAUSED))
        _write_stream(str(state_dir), "kanban_enforce")
        _write_stream(str(state_dir), "gateway")

        result = check_daemon_streams(state_dir=str(state_dir))

        assert result["ok"] is True, result["detail"]
        assert result["detail"] == "all 2 streams healthy"

    def test_reasoning_policy_snapshot_is_excluded_by_name(self, tmp_path):
        """reasoning_policy.json is a CONFIG SNAPSHOT written per template
        apply — one write, idempotent, months-old by design on an unchanged
        fleet. Stamped-stale would be the proxy_launch lie (t_a3636f8f);
        not-checked was the permanent UNVERIFIED this card closes.
        """
        from hscc_daemon.verify import check_daemon_streams
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        snap = state_dir / "reasoning_policy.json"
        snap.write_text(json.dumps(LIVE_REASONING_POLICY))
        _backdate(str(snap), 30 * 86400)  # last template apply: a month ago
        _write_stream(str(state_dir), "gateway")

        result = check_daemon_streams(state_dir=str(state_dir))

        assert result["ok"] is True, result["detail"]
        assert result["detail"] == "all 1 streams healthy"
        assert "reasoning_policy" not in result["detail"]

    def test_one_character_off_the_policy_names_is_still_judged(self, tmp_path):
        """NAME, never shape — both directions at once.

        ``kanban_paused2.json`` (the {} policy shape) and
        ``reasoning_policyX.json`` (the config-snapshot shape) are NOT
        declared. If "skip the two policy files" ever decayed into "skip
        policy-shaped dicts", these would vanish — and so would every future
        policy claim nobody has vetted. They stay ``not-checked`` and hold
        the row UNVERIFIED.
        """
        from hscc_daemon.verify import check_daemon_streams
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        (state_dir / "kanban_paused2.json").write_text("{}")
        (state_dir / "reasoning_policyX.json").write_text(
            json.dumps(LIVE_REASONING_POLICY))
        _write_stream(str(state_dir), "gateway")

        result = check_daemon_streams(state_dir=str(state_dir))

        assert result["ok"] is None, result["detail"]
        assert "kanban_paused2.json: not-checked (no ok/timestamp)" in \
            result["detail"]
        assert "reasoning_policyX.json: not-checked (no ok/timestamp)" in \
            result["detail"]

    # ── the drift guard: the names follow the WRITERS ───────────────────────

    def test_the_exclusion_names_are_the_current_writer_names(self):
        """Pin the literal set against the FOUR writers' own constants.

        The exclusion is by name, so a rename on either side silently re-opens
        the false red: ``check_daemon_streams`` cannot know a file is a launch
        record, a policy document or a config snapshot unless its stem is
        listed. This case is what fails instead.

        Two of the four constants live in hyphenated sibling plugin dirs
        (rolelib.py, cluster_template.py — not importable from this leg), so
        those two are pinned by SOURCE TEXT: the literal default path each
        writer resolves when ``HSCC_REASONING_POLICY`` is unset. A writer that
        renames its file trips this regex; a test that sets the env var
        cannot, and the source string is what actually ships.
        """
        import re
        from pathlib import Path

        from hscc_daemon import health, kanban_live, kanban_pause, verify

        assert health.PROXY_LAUNCH_STREAM in verify._NON_STREAM_STATE_NAMES
        ledger_stem = os.path.basename(kanban_live.LEDGER_PATH)[:-len(".json")]
        assert ledger_stem in verify._NON_STREAM_STATE_NAMES
        # The pause document: the writer's/doctor's own NAME constant (not
        # STATE_PATH — that is a whole-path test fence in this package).
        pause_stem = os.path.splitext(kanban_pause.PAUSED_FILENAME)[0]
        assert pause_stem in verify._NON_STREAM_STATE_NAMES
        # The config snapshot: same literal default in BOTH writers.
        root = Path(__file__).resolve().parents[2]
        pat = re.compile(
            r'HSCC_REASONING_POLICY",\s*"[~]/\.hscc/state/([a-z_]+)\.json"')
        for rel in ("hscc-roles/rolelib.py",
                    "hscc-cluster/cluster_template.py"):
            m = pat.search((root / rel).read_text(encoding="utf-8"))
            assert m, f"{rel}: HSCC_REASONING_POLICY default path not found"
            assert m.group(1) in verify._NON_STREAM_STATE_NAMES, (
                f"{rel} resolves the policy at {m.group(1)!r}, which is not "
                "excluded — the row would go permanently UNVERIFIED again")

    def test_the_cron_watcher_stamps_ride_the_same_predicate(self):
        """One list, one code path: the GAP-B-4 exclusions are a SUBSET of the
        combined predicate, not a second filter that can drift out of it."""
        from hscc_daemon import verify

        watchers = verify._watcher_stream_names()
        assert watchers, "cron_watchers.STREAMS must be importable"
        assert watchers <= verify._non_stream_state_names()
        assert verify._NON_STREAM_STATE_NAMES <= verify._non_stream_state_names()
