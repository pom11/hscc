"""hscc_daemon.orchpad_pad — the widget-safe single-pad projection (t_24bcd722).

All fixtures are SCRUBBED GENERIC (board-1 / 'Sample item' / pad-a): this
suite is public, and nothing here resembles a real operator pad. Every
subprocess branch is driven by a FAKE orchpad or a stubbed resolver, never
the ambient PATH.
"""

import json
import os
import stat

import pytest

from hscc_daemon import orchpad_pad as op


def _raw_item(item_id, **over):
    base = {"id": item_id, "kind": "task", "description": "Sample item",
            "boards": ["board-1"], "priority": 1, "starred": False,
            "status": "todo", "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-02T00:00:00+00:00", "links": {},
            "archived_at": None, "due": "2026-02-01", "remind_at": None,
            "repeat": None, "notes": None, "url": None, "tags": ["tag-a"],
            "parent": None, "completed_at": None}
    base.update(over)
    return base


def _show_payload(items, boards=("board-1",), stats=None):
    by_board = {b: [] for b in boards}
    for it in items:
        for b in it["boards"]:
            by_board.setdefault(b, []).append(it)
    return {"pads": [{"name": "pad-a", "path": "/pad/pad-a",
                      "boards": [{"name": b, "items": by_board.get(b, [])}
                                 for b in boards],
                      "stats": {"total": len(items)}}],
            "stats": stats or {"pads": 1, "total": len(items)}}


def _fake_orchpad(tmp_path, stdout_src):
    """A fake orchpad on PATH whose body is ``stdout_src`` (a printf line)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "orchpad"
    script.write_text("#!/bin/sh\n" + stdout_src + "\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP)
    monkey_path = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
    return monkey_path


def _seeded(tmp_path, payload):
    return ("printf '%s' '"
            + json.dumps(payload).replace("'", "'\\''") + "'")


def test_projection_is_the_fifteen_key_row():
    raw = _raw_item(1)
    [row] = op.project_items([raw])
    assert set(row) == set(op.ITEM_KEYS) == {
        "id", "kind", "description", "boards", "status", "priority", "due",
        "tags", "parent", "subtasks", "has_notes", "has_url", "notes",
        "created", "updated"}
    assert row["id"] == 1 and row["description"] == "Sample item"
    assert row["created"] == "2026-01-01T00:00:00+00:00"  # created_at renamed
    assert row["updated"] == "2026-01-02T00:00:00+00:00"
    assert row["subtasks"] == [] and row["has_notes"] is False
    assert row["notes"] == "" and row["has_url"] is False


def test_multi_board_item_serves_one_row_and_a_honest_speak(tmp_path,
                                                            monkeypatch):
    """Review round 1 (t_24bcd722): a REAL multi-board item ships ONE row.

    Measured with the actual writer (temp pad, `-m 2 board-1 board-2`):
    `show --json` emits a multi-board item once per board and EVERY copy
    carries the FULL boards list — so keeping the FIRST occurrence loses
    nothing, and a flatten without id-dedup served id 2 twice, spoke "3
    items" against stats.total 2, and handed SwiftUI an Identifiable
    collision. Fixture mirrors that measured shape (item 2 under both
    boards). Red without the dedup: ids [1, 2, 2], speak '3 items'.
    """
    items = [_raw_item(1), _raw_item(2, boards=["board-1", "board-2"])]
    payload = _show_payload(items, boards=("board-1", "board-2"))
    monkeypatch.setenv("PATH",
                       _fake_orchpad(tmp_path, _seeded(tmp_path, payload)))
    view = op.run_pad_view()
    served = [row["id"] for row in view["items"]]
    assert served == [1, 2]           # unique, first-occurrence order kept
    assert len(served) == len(set(served))
    assert view["speak"] == "2 items across 2 boards."
    # the survivor keeps the FULL boards list (measured writer property)
    shared = view["items"][1]
    assert shared["boards"] == ["board-1", "board-2"]


def test_project_items_dedupes_by_id_keeping_first():
    """project_items is the ONE flatten guard: duplicate ids collapse here.

    Direct on the projection (every consumer shares it, not just
    run_pad_view): a raw list carrying the same id twice serves one row,
    built from the first occurrence.
    """
    first = _raw_item(2, boards=["board-1", "board-2"], description="Shared item")
    second = _raw_item(2, boards=["board-1", "board-2"], description="Shared item")
    rows = op.project_items([_raw_item(1), first, second])
    assert [r["id"] for r in rows] == [1, 2]
    # a duplicated CHILD would otherwise double-list in its parent's subtasks
    kid = _raw_item(3, parent=1)
    rows = op.project_items([_raw_item(1), kid, dict(kid)])
    assert [r["id"] for r in rows] == [1, 3]
    assert rows[0]["subtasks"] == [3]


def test_long_notes_are_truncated_to_exactly_200_chars():
    """The HARD RULE: a 500-char note leaves the projection 200 chars long."""
    long_notes = "n" * 500
    [row] = op.project_items([_raw_item(1, notes=long_notes)])
    assert len(row["notes"]) == op.NOTES_CAP == 200
    assert row["notes"] == long_notes[:200]
    assert row["has_notes"] is True  # truncated, not dropped


def test_notes_exactly_200_chars_pass_through_untouched():
    exact = "x" * 200
    [row] = op.project_items([_raw_item(1, notes=exact)])
    assert row["notes"] == exact and len(row["notes"]) == 200


def test_has_url_is_boolean_and_the_url_itself_never_ships():
    [row] = op.project_items([_raw_item(1, url="https://example.invalid/x")])
    assert row["has_url"] is True
    assert "url" not in row
    assert "example.invalid" not in json.dumps(row)


def test_subtasks_are_the_derived_child_index():
    rows = op.project_items([
        _raw_item(1),
        _raw_item(2, parent=1),
        _raw_item(3, parent=1),
    ])
    by_id = {r["id"]: r for r in rows}
    # ids stay INTEGERS end to end (measured: a real orchpad pad numbers 1, 2)
    assert by_id[1]["subtasks"] == [2, 3]
    assert by_id[2]["parent"] == 1 and by_id[2]["subtasks"] == []


def test_success_path_serves_the_projection(tmp_path, monkeypatch):
    payload = _show_payload([_raw_item(1, notes="z" * 300),
                             _raw_item(2, status="done")])
    monkeypatch.setenv("PATH", _fake_orchpad(tmp_path, _seeded(tmp_path, payload)))
    got = op.run_pad_view(pad_dir=str(tmp_path / "pad-a"))
    assert got["ok"] is True
    assert got["boards"] == ["board-1"]
    assert [r["id"] for r in got["items"]] == [1, 2]
    assert [r["status"] for r in got["items"]] == ["todo", "done"]
    assert len(got["items"][0]["notes"]) == 200
    assert got["stats"] == {"pads": 1, "total": 2}
    assert got["error"] is None
    assert "2 items" in got["speak"]


def test_the_command_is_show_json_never_color(tmp_path, monkeypatch):
    """One read-only command, the same `show` verb the overview surface uses."""
    captures = tmp_path / "argv.txt"
    body = ("printf '%s' \"$*\" > '" + str(captures) + "'; "
            + _seeded(tmp_path, _show_payload([])))
    monkeypatch.setenv("PATH", _fake_orchpad(tmp_path, body))
    got = op.run_pad_view()
    assert got["ok"] is True
    argv = captures.read_text()
    assert argv.startswith("show --json --color never")
    assert "--all-under" not in argv  # the single-pad read is NOT the overview


def test_every_return_path_carries_the_same_key_set(tmp_path, monkeypatch):
    """The unconditional-shape promise the /v1/orchpad row publishes."""
    expected = {"ok", "boards", "items", "stats", "error", "speak"}
    # missing binary:
    monkeypatch.setattr(op, "resolve_orchpad_bin", lambda: None)
    assert set(op.run_pad_view()) == expected
    assert op.run_pad_view()["ok"] is False
    monkeypatch.undo()

    # empty pads is a real answer, not a failure — same keys, ok True:
    monkey_path = _fake_orchpad(tmp_path,
                                "printf '%s' '{\"pads\":[],\"stats\":{}}'")
    monkeypatch.setenv("PATH", monkey_path)
    got = op.run_pad_view()
    assert set(got) == expected and got["ok"] is True and got["items"] == []
    assert got["speak"] == "Pad is empty."

    # unparsable JSON: still exactly the key set, ok False:
    fake = tmp_path / "bin" / "orchpad"
    fake.write_text("#!/bin/sh\nprintf '%s' 'not json'\n")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP)
    got = op.run_pad_view()
    assert set(got) == expected and got["ok"] is False
    assert "unparsable" in got["error"]


def test_nonzero_exit_carries_the_reason_not_a_raise(tmp_path, monkeypatch):
    monkey_path = _fake_orchpad(tmp_path,
                                "printf 'boom' >&2; exit 3")
    monkeypatch.setenv("PATH", monkey_path)
    got = op.run_pad_view()
    assert got["ok"] is False and "exited 3" in got["error"]


def test_run_pad_view_never_raises_on_timeout(tmp_path, monkeypatch):
    monkey_path = _fake_orchpad(tmp_path, "sleep 5")
    monkeypatch.setenv("PATH", monkey_path)
    got = op.run_pad_view(timeout_s=0.2)
    assert got["ok"] is False and "timed out" in got["error"]


@pytest.mark.parametrize("verb", ["-t", "check", "delete"])
def test_mutating_verbs_are_never_the_configured_command(verb):
    """Read-only by construction: SHOW_ARGS is the whole command minus the
    optional pad dir, and it names only the read verb."""
    assert op.SHOW_ARGS[0] == "show"
    assert verb not in op.SHOW_ARGS
