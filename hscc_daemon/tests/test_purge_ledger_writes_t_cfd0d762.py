"""The two ledger writes `project remove --purge` reaches into (W2-5).

Both live on the daemon's side of the fence because both files are the
daemon's own documents, written under the daemon's own discipline. The tests
pin the two properties that matter to a RETIREMENT path:

  * an absent entry changes NOTHING on disk (no file created, no mtime bump),
    so a purge of a project that never had an entry cannot leave one behind;
  * a present entry goes, and NOTHING ELSE goes with it.
"""

import json
import os

from hscc_daemon import merge_queue, orch_waker


# --------------------------------------------------------------------------- #
# orch_waker.drop_orch_map_entry
# --------------------------------------------------------------------------- #

def test_drop_orch_map_entry_removes_only_its_own_board(tmp_path):
    f = tmp_path / "orch_waker.json"
    f.write_text(json.dumps({
        "enabled": False, "poll_s": 45,
        "orch_map": {"alpha": "alpha-orch", "beta": "beta-orch"},
    }))
    before = f.stat().st_mtime_ns

    assert orch_waker.drop_orch_map_entry("alpha", path=str(f)) == "dropped"

    doc = json.loads(f.read_text())
    assert doc["orch_map"] == {"beta": "beta-orch"}
    # an unrelated operator knob survives its own rewrite
    assert doc["enabled"] is False and doc["poll_s"] == 45
    assert f.stat().st_mtime_ns >= before


def test_drop_orch_map_entry_absent_board_writes_nothing(tmp_path):
    f = tmp_path / "orch_waker.json"
    payload = json.dumps({"orch_map": {"beta": "beta-orch"}})
    f.write_text(payload)
    before = (f.stat().st_mtime_ns, payload)

    assert orch_waker.drop_orch_map_entry("alpha", path=str(f)) == "nothing"

    assert f.read_text() == before[1]           # byte-identical, untouched
    assert f.stat().st_mtime_ns == before[0]


def test_drop_orch_map_entry_absent_file_is_nothing_not_a_created_file(tmp_path):
    f = tmp_path / "nope" / "orch_waker.json"
    assert orch_waker.drop_orch_map_entry("alpha", path=str(f)) == "nothing"
    assert not f.exists()


def test_drop_orch_map_entry_refuses_a_non_object_document(tmp_path):
    """A junk config is reported, never rewritten — the same refusal
    `set_enabled` makes."""
    f = tmp_path / "orch_waker.json"
    f.write_text("[1, 2, 3]")
    try:
        orch_waker.drop_orch_map_entry("alpha", path=str(f))
    except ValueError:
        pass
    else:
        raise AssertionError("a non-object document must raise, not be rewritten")
    assert f.read_text() == "[1, 2, 3]"


# --------------------------------------------------------------------------- #
# merge_queue.drop_project_state
# --------------------------------------------------------------------------- #

def _seed_queue(tmp_path, projects):
    f = tmp_path / "merge-queue.json"
    merge_queue.save_state({"version": merge_queue.STATE_VERSION,
                            "projects": projects}, path=str(f))
    return f


def test_drop_project_state_removes_the_whole_project_entry(tmp_path):
    f = _seed_queue(tmp_path, {
        "alpha": {"enabled": None, "paused": False, "queue": [{"pr": 7}],
                  "waiting": [], "held": [], "fix_cards": {},
                  "in_flight": None, "last": None},
        "beta": {"enabled": True, "paused": False, "queue": [], "waiting": [],
                 "held": [], "fix_cards": {}, "in_flight": None, "last": None},
    })

    assert merge_queue.drop_project_state("alpha", path=str(f)) is True

    doc = json.loads(f.read_text())
    assert list(doc["projects"]) == ["beta"]
    # the survivor is untouched, not merely un-queued
    assert doc["projects"]["beta"]["enabled"] is True


def test_drop_project_state_absent_project_writes_nothing(tmp_path):
    f = _seed_queue(tmp_path, {"beta": {}})
    before = f.read_text()

    assert merge_queue.drop_project_state("alpha", path=str(f)) is False

    assert f.read_text() == before       # no generated_at stamp, no rewrite


def test_drop_project_state_absent_file_is_false_and_creates_nothing(tmp_path):
    f = tmp_path / "sub" / "merge-queue.json"
    assert merge_queue.drop_project_state("alpha", path=str(f)) is False
    assert not os.path.exists(f)
