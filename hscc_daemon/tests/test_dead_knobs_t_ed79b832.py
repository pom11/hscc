"""Findings 6 + 7 (card t_ed79b832): knobs that do what they say, or nothing.

Finding 6 — ``HSCC_WORKER_MAX_RUNTIME_MINUTES`` was read at import in
``lifecycle.py`` and referenced NOWHERE else: no worker runtime cap exists at
any value. Dead policy surface deleted rather than silently wired to a new
kill-path decision (that decision was never made).

Finding 7 — ``HSCC_HEAL_BREAKER_SUSPEND_S`` moved ONLY the reported
``suspended_s`` of a trip; every refuse decision reads the WINDOW
(``_suspended_from``). Red on the base tree: the trip below reports a
remaining suspension of 900 s (the default knob echo) while the ONE
arithmetic the refuse path uses — and the operator alert right below it
quotes — says 100 s. After the fix the trip returns the true value, and
neither dead name is read anywhere in ``hscc_daemon`` any more.
"""

import pathlib
import re

import pytest

from hscc_daemon import heal_breaker, lifecycle

DAEMON_DIR = pathlib.Path(heal_breaker.__file__).parent

_COMMENT = re.compile(r"#[^\n]*")


def _strip_comments(src):
    """Blank out comments so a knob's name may survive in EXPLANATORY prose
    (the deletion comments below) without tripping the scan. String literals
    are KEPT: the scan looks for a quoted env name, and only ``environ``
    reading one is a live read."""
    return _COMMENT.sub("", src)


class TestNoDeadKnobs:
    """Finding 6: the name must stop existing, not just stop mattering."""

    def test_worker_max_runtime_constant_is_gone(self):
        assert not hasattr(lifecycle, "WORKER_MAX_RUNTIME_MINUTES"), (
            "HSCC_WORKER_MAX_RUNTIME_MINUTES gates nothing — the constant "
            "must go, not gain a comment")

    @pytest.mark.parametrize("name", [
        "HSCC_WORKER_MAX_RUNTIME_MINUTES",
        "HSCC_HEAL_BREAKER_SUSPEND_S",
    ])
    def test_dead_guard_env_is_read_anywhere(self, name):
        offenders = [
            p.name for p in sorted(DAEMON_DIR.glob("*.py"))
            if re.search(rf'environ(?:\.get)?[^)\n]*"{name}"', _strip_comments(p.read_text()))
        ]
        assert not offenders, (
            f"{name} gates no decision and must not be read at all, found in "
            f"{offenders}")


class TestTripReportIsTruthful:
    """Finding 7: the trip-time number IS the refuse-path arithmetic."""

    @pytest.fixture
    def ledger(self, tmp_hfcc_dir, monkeypatch):
        # Same ledger redirect as test_heal_breaker.py (conftest's autouse
        # already points HEAL_BREAKER_FILE at the tmp home; this mirrors the
        # sibling file so the class is self-contained).
        path = str(tmp_hfcc_dir / "heal-breaker-rc.json")
        monkeypatch.setattr(heal_breaker, "HEAL_BREAKER_FILE", path)
        return path

    def test_trip_reports_the_true_remaining_suspension(self, ledger):
        cap = heal_breaker.HEAL_BREAKER_MAX
        window = heal_breaker.HEAL_BREAKER_WINDOW_S
        base = 1_000_000.0
        # Four strikes at one point in time: that is exactly the trip action.
        for _ in range(cap + 1):
            heal_breaker.note_heal("192.0.2.7", now=base)
        # A later tick at `late` while the strikes are STILL inside the window:
        # it trips again (a strike accrues) and must report the remaining
        # suspension measured at `late` — oldest strike + window - late, NOT a
        # second duration.
        late = base + 0.8 * window
        res = heal_breaker.note_heal("192.0.2.7", now=late)
        assert res["tripped"] is True
        expected = pytest.approx(0.2 * window, rel=1e-9)
        assert res["suspended_s"] == expected, (
            "the trip-time report disagrees with _suspended_from()/suspended()"
            " — the two must be ONE arithmetic (finding 7)")
        # And the refuse path itself, which is what operators are actually
        # protected by, says the same number at the same instant.
        assert heal_breaker.suspended("192.0.2.7", now=late) == expected
