"""GET /v1/orchpad/overview — exactly the shared backend's payload (t_e4e700fd).

The parity contract mirrors test_routes_merge_queue.py: the route may not own
a projection. Whatever ``hscc_daemon.orchpad_overview.run_overview`` answers
is what the route serves, so the route and the ``orchpad_overview`` agent
tool cannot disagree. A FAKE orchpad on PATH keeps the leg hermetic.
"""

import json
import os
import stat

import api_server

from hscc_daemon import orchpad_overview as oo

from test_api import RunningServer

_SEED = {"pads": [{"name": "main-orch", "path": "/p/main-orch/plugins/orchpad",
                   "boards": [], "stats": {"total": 3, "done": 1}}],
        "stats": {"pads": 1, "total": 3}}


def _fake_orchpad(tmp_path, captures):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "orchpad"
    script.write_text(
        "#!/bin/sh\n"
        f"printf '%s' \"$*\" > '{captures}/argv.txt'\n"
        "printf '%s' '" + json.dumps(_SEED).replace("'", "'\\''") + "'\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP)
    return str(bin_dir)


def test_route_serves_the_backend_payload(tmp_path, monkeypatch):
    captures = tmp_path / "captures"
    captures.mkdir()
    monkeypatch.setenv("PATH",
                       _fake_orchpad(tmp_path, captures) + os.pathsep
                       + os.environ.get("PATH", ""))
    # ambient-home ladder, hermetically: HERMES_HOME=<tmp> resolves to
    # <tmp>/profiles via the SAME default the agent tool uses.
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))

    srv = RunningServer(hscc_dir=str(tmp_path / "hscc"))
    try:
        token = api_server.load_token(srv.server.ctx.hscc_dir)
        status, payload = srv.request(token=token, path="/v1/orchpad/overview")
    finally:
        srv.close()

    assert status == 200
    assert payload["ok"] is True
    assert payload["pads"] == _SEED["pads"] and payload["stats"] == _SEED["stats"]
    # the intent env steered the profiles dir into the fake's argv
    assert str(tmp_path / "profiles") in _captured_argv(captures)
    # parity: byte-for-byte the backend's direct answer for the same dir
    direct = oo.run_overview(profiles_dir=str(tmp_path / "profiles"))
    assert {k: payload[k] for k in direct} == direct


def _captured_argv(captures):
    with open(os.path.join(str(captures), "argv.txt")) as fh:
        return fh.read()


def test_route_survives_a_missing_orchpad_with_200_ok_false(tmp_path, monkeypatch):
    """The standalone tool may legitimately be absent; the route reports that
    as data (ok=false), never as a 500."""
    monkeypatch.setattr(oo, "resolve_orchpad_bin", lambda: None)
    srv = RunningServer(hscc_dir=str(tmp_path / "hscc"))
    try:
        token = api_server.load_token(srv.server.ctx.hscc_dir)
        status, payload = srv.request(token=token, path="/v1/orchpad/overview")
    finally:
        srv.close()
    assert status == 200
    assert payload["ok"] is False and payload["pads"] == []
    assert "not installed" in payload["error"]
