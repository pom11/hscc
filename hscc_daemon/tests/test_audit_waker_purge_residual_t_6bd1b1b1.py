"""AUDIT t_6bd1b1b1 F2 — the W2-5 purge clears the board from the waker
STATE document as well as the ``orch_map`` config
(docs/audit/2026-12/AUDIT-project-provisioning.md, finding F2).

History: this started as a ``xfail(strict=True)`` repro. Fix card
t_39095803 ruled on the LEFT question: the residual was real, but the
repro's PATH premise was wrong — it planted state at ``<dir>/state.json``,
a sibling of the config, and production NEVER writes such a file. The two
artefacts are (orch_waker.py module constants + ``_waker_files``):

  * config:  ``~/.hscc/orch_waker.json``        (DEFAULT_CONFIG_PATH)
  * state:   ``~/.hscc/state/orch_waker.json``  (DEFAULT_STATE_PATH)

So the fix greens an HONEST scenario (both paths explicit, the state under
a ``state/`` subdir like the real root) rather than a sibling-clearing
one. The xfail marker is deleted; the test now runs green as the LAW:

``project remove --purge``'s one waker write — ``drop_orch_map_entry`` —
clears the board from BOTH files, each with the never-create/never-stamp
write discipline, foreign keys and other boards' entries carried through.
"""

import json

import pytest

from hscc_daemon import orch_waker as ow

T0 = 1_800_000_000.0


def _seed(tmp_path):
    """Config + state planted on the REAL shapes (state under ``state/``).

    ``demo`` is retired at fail_threshold (DEFAULT_FAIL_THRESHOLD = 3) with
    live bookkeeping in every per-board key; ``keep`` is a board that must
    survive untouched; ``autodown`` is a FOREIGN key of the shared document.
    """
    cfg = tmp_path / "orch_waker.json"
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    state = state_dir / "orch_waker.json"
    cfg.write_text(json.dumps(
        {"enabled": True, "orch_map": {"demo": "demo-orch",
                                       "keep": "keep-orch"}}))
    state.write_text(json.dumps({
        "last": {"demo": 42, "keep": 7},
        "pending": {"demo": [43]},
        "sent": {"demo": 43},
        "fail": {"demo": {"n": 3, "at": T0}, "keep": {"n": 1, "at": T0}},
        "paneless": {"demo": {"at": T0, "n": 2, "profile": "demo-orch",
                              "reason": "no pane"}},
        "orch_map_fp": "fp",
        "autodown": {"last_run": T0},
    }))
    return cfg, state


def test_purge_drops_orch_map_AND_per_board_waker_state(tmp_path):
    cfg, state = _seed(tmp_path)

    # THE purge write (project_lifecycle.py _drop_waker_entry -> this):
    assert ow.drop_orch_map_entry("demo", path=str(cfg),
                                  state_path=str(state)) == "dropped"

    doc = json.loads(cfg.read_text())
    assert "demo" not in doc["orch_map"]
    assert doc["orch_map"] == {"keep": "keep-orch"}

    st = json.loads(state.read_text())
    for key in ("last", "pending", "sent", "fail", "paneless"):
        assert "demo" not in st[key], f"{key} still carries the retired board"

    # Nothing else moved: the other board, the fingerprint, the foreign key.
    assert st["last"] == {"keep": 7}
    assert st["fail"] == {"keep": {"n": 1, "at": T0}}
    assert st["orch_map_fp"] == "fp"
    assert st["autodown"] == {"last_run": T0}

    # Harm corollary: the re-created slug starts clean — no inherited
    # backoff window on its first delivery attempt.
    fails = ow.fail_state(ow.load_state(state_path=str(state)))
    assert ow.backoff_seconds_left(fails.get("demo"), T0 + 1.0) == 0


def test_purge_never_creates_or_stamps_a_waker_file(tmp_path):
    """Write discipline of the STATE half (the shared-document rule)."""
    # Absent state file: "nothing", and NO file is created.
    missing = tmp_path / "state" / "orch_waker.json"
    assert ow.drop_board_state("demo", state_path=str(missing)) == "nothing"
    assert not missing.exists()

    cfg, state = _seed(tmp_path)
    before = state.read_text()

    # Board has no entry anywhere: "nothing", the document is NOT rewritten.
    assert ow.drop_board_state("absent-board", state_path=str(state)) \
        == "nothing"
    assert state.read_text() == before

    # A non-object document refuses to be rewritten (caller reports failed).
    junk = tmp_path / "junk.json"
    junk.write_text("[1, 2]")
    with pytest.raises(ValueError):
        ow.drop_board_state("demo", state_path=str(junk))

    # The combined verb over an absent config still clears state alone.
    assert ow.drop_orch_map_entry(
        "demo", path=str(tmp_path / "no-config.json"),
        state_path=str(state)) == "dropped"
    assert "demo" not in json.loads(state.read_text())["fail"]
