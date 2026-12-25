"""Gate on carrier 0019 — the dispatcher-side half of the disk watermarks.

The two 5 GB thresholds live one per repo (hscc has no hermes import at
dispatch time, and a dispatcher must not reach across a repo boundary to
decide whether it may spawn), so they can only drift silently. This test is
what stops the drift: it reads the 0019 patch text and pins the hermes
constant to ``disk_pressure.REFUSE_FREE_BYTES``.

It also pins the three properties the card demands of the refusal, because a
patch that ships the number but loses the semantics is a green test over a
wrong dispatcher:

  * the refusal is NAMED (the log line says what it is doing and why),
  * it defers rather than drops (cards stay ``ready``),
  * the capacity source is a stubbed module seam, so the suite never fills or
    unmounts a real volume.
"""

from __future__ import annotations

import re
from pathlib import Path

from hscc_daemon import disk_pressure

PATCH_DIR = Path(__file__).resolve().parents[2] / "patches" / "hermes"


def _patch_0019():
    hits = sorted(PATCH_DIR.glob("0019-*.patch"))
    assert len(hits) == 1, f"exactly one 0019 carrier patch expected, got {hits}"
    return hits[0], hits[0].read_text(encoding="utf-8")


def test_hermes_refuse_threshold_matches_hscc_exactly():
    name, text = _patch_0019()
    m = re.search(r"^\+DISK_REFUSE_FREE_BYTES = (\d+) \* (\d+) \*\* (\d+)",
                  text, re.MULTILINE)
    assert m, "0019 must ship DISK_REFUSE_FREE_BYTES as a named constant"
    hermes_value = int(m.group(1)) * int(m.group(2)) ** int(m.group(3))
    assert hermes_value == disk_pressure.REFUSE_FREE_BYTES, (
        f"{name.name}: hermes refuses at {hermes_value} but the hscc stamp "
        f"publishes {disk_pressure.REFUSE_FREE_BYTES} — the status surface "
        "and the dispatcher would disagree about when starts are refused"
    )


def test_refusal_is_named_defers_and_stays_read_only():
    _, text = _patch_0019()
    # NAMED: the operator reads WHY in the dispatch log, not a silent no-op.
    assert "refusing new worker starts" in text
    assert "deferred, not dropped" in text
    # Read-only: the only fs call the gate makes is the probe itself.
    assert "os.statvfs" in text
    for banned in ("os.remove", "shutil.rmtree", "os.unlink", "rimraf"):
        assert banned not in text, f"cleanup call {banned!r} in a measure-only gate"
    # Cards stay ready, nothing half-started.
    assert 'row.status == "ready"' in text
    assert "claim_lock" in text


def test_capacity_source_is_a_stubbed_seam_neutralized_suite_wide():
    _, text = _patch_0019()
    assert "def _disk_free_bytes" in text, "capacity source must be a seam"
    assert "tests/conftest.py" in text, (
        "the conftest must neutralize the new seam, or every dispatch test in "
        "the suite inherits the runner's real free space"
    )
    assert "lambda path=None: None" in text


def test_guard_ships_its_own_tests():
    _, text = _patch_0019()
    assert "test_kanban_disk_guard.py" in text
    for must_have in ("test_dispatch_refuses_starts_under_the_watermark",
                      "test_refusal_defers_not_drops",
                      "test_unknown_free_space_imposes_no_restriction"):
        assert must_have in text, f"{must_have} missing from the carrier"
