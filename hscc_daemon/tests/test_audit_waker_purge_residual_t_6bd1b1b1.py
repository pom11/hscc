"""AUDIT t_6bd1b1b1 — W2-5 purge leaves per-board waker state behind
(docs/audit/2026-12/AUDIT-project-provisioning.md, finding F2).

READ-ONLY audit: this test PINS CURRENT BEHAVIOUR (passes today); a fix card
inverts the pin.

The purge's ONE waker write is ``drop_orch_map_entry`` — it clears the
config's ``orch_map`` routing entry (orch_waker.py:2359+). The STATE document
is a different file, and its per-board entries (``fail``, ``paneless``,
``last``/``pending``/``sent``) have NO purge-time cleanup: the only pops are a
successful delivery (orch_waker.py:1601) or the no-window path (1626). A
retired board's entries therefore outlive the project, and the board is the
KEY — a re-created board reusing the slug reads the retired project's
consecutive-failure counter on its very first tick.

SHOULD: ``project remove --purge`` clears the board's entries from the waker
state document, exactly as it clears the ``orch_map`` entry — its own
docstring reasoning applies verbatim to BOTH files: "a stale entry outranks…
would silently wake/mis-handle the re-created board".
"""

import json
from pathlib import Path

from hscc_daemon import orch_waker as ow

T0 = 1_800_000_000.0


def test_purge_drops_orch_map_but_leaves_per_board_fail_state(tmp_path):
    cfg = tmp_path / "orch-waker.json"
    state = tmp_path / "state.json"
    cfg.write_text(json.dumps(
        {"enabled": True, "orch_map": {"demo": "demo-orch"}}))
    # demo retired at fail_threshold (DEFAULT_FAIL_THRESHOLD = 3):
    state.write_text(json.dumps(
        {"last": {"demo": 42}, "pending": {"demo": [43]},
         "fail": {"demo": {"n": 3, "at": T0}}}))

    # The ONE waker write the purge sequence performs
    # (project_lifecycle.py:1464 -> 1354 -> this function):
    assert ow.drop_orch_map_entry("demo", path=str(cfg)) == "dropped"
    assert "demo" not in json.loads(cfg.read_text())["orch_map"]

    # Residual: the state document is untouched, board-keyed as ever.
    st = ow.load_state(state_path=str(state))
    fails = ow.fail_state(st)
    assert "demo" in fails, "pin: state residual survives the purge"

    # Consequence if the slug is reused: the FIRST delivery attempt lands
    # inside the retired project's backoff window and is silently skipped.
    left = ow.backoff_seconds_left(fails["demo"], T0 + 1.0)
    assert left > 0, "pin: stale fail entry suppresses a re-created board"
