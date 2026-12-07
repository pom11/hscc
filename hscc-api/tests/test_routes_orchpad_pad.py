"""GET /v1/orchpad — the projected single-pad view over real HTTP (t_24bcd722).

Mirrors test_routes_orchpad.py: the route may not own a projection —
whatever ``hscc_daemon.orchpad_pad.run_pad_view`` answers is what the route
serves, so the route and the backend cannot disagree. A FAKE orchpad on PATH
keeps the leg hermetic; every fixture is SCRUBBED GENERIC (board-1,
'Sample item', pad-a).
"""

import json
import os
import stat

import api_server

from hscc_daemon import orchpad_pad as opp

from test_api import RunningServer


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


_SEED = {"pads": [{"name": "pad-a", "path": "/pad/pad-a",
                   "boards": [{"name": "board-1", "items": [
                       _raw_item("t1", notes="n" * 500),
                       _raw_item("t2", status="done",
                                 url="https://example.invalid/doc")]}],
                   "stats": {"total": 2}}],
        "stats": {"pads": 1, "total": 2}}


def _fake_orchpad(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "orchpad"
    script.write_text(
        "#!/bin/sh\n"
        "printf '%s' '" + json.dumps(_SEED).replace("'", "'\\''") + "'\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP)
    return str(bin_dir)


def _serve(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", _fake_orchpad(tmp_path) + os.pathsep
                       + os.environ.get("PATH", ""))
    srv = RunningServer(hscc_dir=str(tmp_path / "hscc"))
    return srv


def test_route_serves_the_backend_projection(tmp_path, monkeypatch):
    srv = _serve(tmp_path, monkeypatch)
    try:
        token = api_server.load_token(srv.server.ctx.hscc_dir)
        status, payload = srv.request(token=token, path="/v1/orchpad")
    finally:
        srv.close()

    assert status == 200
    assert payload["ok"] is True
    assert set(payload) == {"ok", "boards", "items", "stats", "error", "speak"}
    assert payload["boards"] == ["board-1"]
    assert [i["id"] for i in payload["items"]] == ["t1", "t2"]
    # parity: byte-for-byte the backend's direct answer
    direct = opp.run_pad_view()
    assert {k: payload[k] for k in direct} == direct


def test_notes_over_200_chars_never_cross_the_wire(tmp_path, monkeypatch):
    """The HARD RULE measured over real HTTP: a 500-char note arrives <=200."""
    srv = _serve(tmp_path, monkeypatch)
    try:
        token = api_server.load_token(srv.server.ctx.hscc_dir)
        status, payload = srv.request(token=token, path="/v1/orchpad")
    finally:
        srv.close()
    assert status == 200
    for item in payload["items"]:
        assert len(item["notes"]) <= 200
    assert len(payload["items"][0]["notes"]) == 200
    assert payload["items"][0]["has_notes"] is True


def test_url_never_ships_only_has_url(tmp_path, monkeypatch):
    srv = _serve(tmp_path, monkeypatch)
    try:
        token = api_server.load_token(srv.server.ctx.hscc_dir)
        status, payload = srv.request(token=token, path="/v1/orchpad")
    finally:
        srv.close()
    row = payload["items"][1]
    assert row["has_url"] is True
    assert "url" not in row
    assert "example.invalid" not in json.dumps(payload)


def test_route_survives_a_missing_orchpad_with_200_ok_false(tmp_path,
                                                            monkeypatch):
    """A missing standalone tool is DATA (ok=false, same key set), never 500."""
    monkeypatch.setattr(opp, "resolve_orchpad_bin", lambda: None)
    srv = RunningServer(hscc_dir=str(tmp_path / "hscc"))
    try:
        token = api_server.load_token(srv.server.ctx.hscc_dir)
        status, payload = srv.request(token=token, path="/v1/orchpad")
    finally:
        srv.close()
    assert status == 200
    assert payload["ok"] is False and payload["items"] == []
    assert "not installed" in payload["error"]
    # the degraded answer has the SAME top-level key set as the healthy one
    assert set(payload) == {"ok", "boards", "items", "stats", "error", "speak"}


def test_sibling_routes_stay_distinct(tmp_path):
    """`/v1/orchpad` never shadows `/v1/orchpad/overview`: both registered,
    each request reaches its own handler (the identity the doc rows promise)."""
    by_path = {}
    for probe in ("/v1/orchpad", "/v1/orchpad/overview"):
        for method, pattern, handler in api_server.ROUTES:
            if method == "GET" and pattern.match(probe):
                by_path[probe] = handler.__name__
                break  # first match == the live dispatcher's winner
    assert by_path["/v1/orchpad"] == "handle_orchpad"
    assert by_path["/v1/orchpad/overview"] == "handle_orchpad_overview"
