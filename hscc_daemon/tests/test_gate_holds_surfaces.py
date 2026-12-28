"""NESTED 07 surface laws: gate holds reach `hscc kanban blocked` (listing +
--json) and the `hscc status` section. Both render through
gate_holds.render_holds — the NAMED reason, never a silent not-started.
"""

import json

from hscc_daemon import gate_holds as gh
from hscc_daemon import kanban_blocked as kbx

_HOLD = {"board": "proj", "id": "t9", "title": "wire it", "status": "ready",
         "reason": "resource 'staging' is held by the operator: mine",
         "held_since": 900, "first_held": 900, "held_s": 7200}


def _fake_result():
    return {"boards": 2, "holds": [dict(_HOLD)], "errors":
             ["board 'gone' unreadable: locked"]}


class TestKanbanBlockedSurface:
    def test_json_carries_named_holds_and_errors(self, monkeypatch, capsys):
        monkeypatch.setattr(gh, "collect_holds", lambda **kw: _fake_result())
        # empty blocked listing: only the gate-held section must answer
        monkeypatch.setattr(kbx, "list_blocked_tasks",
                            lambda **kw: {"boards": 2, "tasks": [], "errors": []})
        rc = kbx.cmd_blocked(["--json"], True, None)
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        holds = out["holds"]
        assert holds[0]["board"] == "proj" and holds[0]["id"] == "t9"
        assert "operator: mine" in holds[0]["reason"]
        assert any("gone" in e for e in out["errors"])

    def test_human_listing_shows_held_row(self, monkeypatch, capsys):
        monkeypatch.setattr(gh, "collect_holds", lambda **kw: _fake_result())
        monkeypatch.setattr(kbx, "list_blocked_tasks",
                            lambda **kw: {"boards": 2, "tasks": [], "errors": []})
        rc = kbx.cmd_blocked([], False, None)
        assert rc == 0
        text = capsys.readouterr().out
        assert "proj/t9" in text
        assert "operator: mine" in text


class TestStatusSurface:
    def test_render_lines_feed_the_status_section(self):
        # The status surface prints render_holds output verbatim; pin the
        # exact shape it prints (board/id + reason + honest UNKNOWN row).
        lines = gh.render_holds([dict(_HOLD)], ["board 'gone' unreadable: locked"])
        assert any(l.startswith("proj/t9 — ") and "operator: mine" in l
                   for l in lines)
        assert any(l.startswith("gate holds: UNKNOWN — ") for l in lines)
