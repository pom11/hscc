"""AUDIT t_6bd1b1b1 — W2-5 purge leaves per-board waker state behind
(docs/audit/2026-12/AUDIT-project-provisioning.md, finding F2).

Convention (reviewer 18:53): the repro asserts the CORRECT behaviour and
carries @pytest.mark.xfail(strict=True, ...). The fix PR normally deletes
the marker; fix PR 1058 KEPT it — see the finding's LEFT note in the
audit doc: clearing the REAL stamp at <root>/state/orch_waker.json needs
a design call on how the state path reaches the drop, and a
sibling-<dir>/state.json fix would be test-green but prod-dead.

The purge's ONE waker write is ``drop_orch_map_entry`` — it clears the
config's ``orch_map`` routing entry (orch_waker.py:2359+). The STATE document
is a different file, and its per-board entries (``fail``, ``paneless``,
``last``/``pending``/``sent``) have NO purge-time cleanup: the only pops are a
successful delivery (orch_waker.py:1601) or the no-window path (1626). A
retired board's entries therefore outlive the project, and the board is the
KEY — a re-created board reusing the slug reads the retired project's
consecutive-failure counter on its very first tick.

LAW: ``project remove --purge`` clears the board's entries from the waker
state document, exactly as it clears the ``orch_map`` entry — its own
docstring reasoning applies verbatim to BOTH files: "a stale entry
outranks… would silently wake/mis-handle the re-created board".
"""

import json

import pytest

from hscc_daemon import orch_waker as ow

T0 = 1_800_000_000.0


@pytest.mark.xfail(
    strict=True,
    reason="AUDIT t_6bd1b1b1 F2: the purge drops the orch_map entry but "
           "never clears the board's fail/paneless/last entries from the "
           "waker state document (orch_waker.py:2359+ clears config only)",
)
def test_purge_must_clear_per_board_waker_state_entries(tmp_path):
    cfg = tmp_path / "orch-waker.json"
    state = tmp_path / "state.json"
    cfg.write_text(json.dumps(
        {"enabled": True, "orch_map": {"demo": "demo-orch"}}))
    # demo retired at fail_threshold (DEFAULT_FAIL_THRESHOLD = 3):
    state.write_text(json.dumps(
        {"last": {"demo": 42}, "pending": {"demo": [43]},
         "fail": {"demo": {"n": 3, "at": T0}}}))

    # The ONE waker write the purge sequence performs
    # (project_lifecycle.py:1464 -> 1354 -> this function) — correct today:
    assert ow.drop_orch_map_entry("demo", path=str(cfg)) == "dropped"
    assert "demo" not in json.loads(cfg.read_text())["orch_map"]

    # LAW: the same purge must leave no per-board entries in the state doc.
    st = ow.load_state(state_path=str(state))
    fails = ow.fail_state(st)
    assert "demo" not in fails, \
        "the retired board's fail entry survived the purge"

    # Harm corollary: with the entry gone, a re-created slug starts clean —
    # no inherited backoff window on its first delivery attempt.
    left = ow.backoff_seconds_left(fails.get("demo"), T0 + 1.0)
    assert left == 0
