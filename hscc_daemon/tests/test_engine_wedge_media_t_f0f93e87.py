"""Media-unit liveness (F3, t_f0f93e87).

docs/design/media-4node-shape-t_5cb98093.md §4 F3 + media-serving.md §5
rule 4: a ``kind: image|video`` unit is a SGLang-Diffusion server with no
token stream. Its liveness probe is GET /v1/models reachability ONLY — a
chat-completions probe against a diffusion port is meaningless BY DESIGN
and must never be sent. These tests pin:

  1. a media unit is judged solely by the /v1/models probe (a healthy
     media unit is green with ZERO generation calls),
  2. an unanswered /v1/models is the media wedge signal (debounced),
  3. a refused connection is "down" (F1, generic path), never a wedge,
  4. strike math is per-unit: a media streak never moves a chat unit's
     streak and vice versa,
  5. NO chat-probe path reaches a non-chat unit: the engine_wedge loop,
     verify.check_chat_roundtrip, and lifecycle's serve-verify all
     refuse to send chat traffic to a media port,
  6. the raw /v1/models probe classification against REAL sockets
     (answered / refused / stalled / garbage body).

All hermetic: probes monkeypatched or in-process http.server fixtures;
the autouse _isolate_hscc conftest fixture keeps every state write in a
per-test tmp dir.
"""

import http.server
import json
import socket
import threading
import time

import pytest

from hscc_daemon import health
from hscc_daemon import serving
from hscc_daemon import state


CHAT = {"id": "chat-8000", "role": "worker", "model": "m",
        "nodes": ["192.0.2.1"], "port": 8000}
MEDIA_IMG = {"id": "flux-8001", "role": "worker", "kind": "image",
             "nodes": ["192.0.2.4"], "port": 8001}
MEDIA_VID = {"id": "ltx-8002", "role": "worker", "kind": "video",
             "nodes": ["192.0.2.4"], "port": 8002}


@pytest.fixture(autouse=True)
def _reset_engine_wedge_state():
    health._engine_wedge_units.clear()
    yield
    health._engine_wedge_units.clear()


def _patch_serving(monkeypatch, units):
    monkeypatch.setattr(serving, "load_serving",
                        lambda: {"version": 2, "units": units})


def _read(stream):
    return state.read_state(stream)


class _Probes:
    """Spy pair: generation (chat) + models (media). Records every call;
    each has an overridable verdict."""

    def __init__(self, gen_ok=True, models_ok=True, models_error=""):
        self.gen_calls, self.models_calls = [], []
        self.gen_result = ({"ok": True, "status": 200, "text": "ok", "error": ""}
                           if gen_ok else
                           {"ok": False, "status": 200, "error": "wedged"})
        self.models_result = ({"ok": True, "status": 200, "error": ""}
                              if models_ok else
                              {"ok": False, "status": None,
                               "error": models_error})

    def generation(self, node, port, timeout=None, max_tokens=None):
        self.gen_calls.append((node, port))
        return dict(self.gen_result)

    def models(self, node, port, timeout=None):
        self.models_calls.append((node, port))
        return dict(self.models_result)


def _wire(monkeypatch, units, probes):
    _patch_serving(monkeypatch, units)
    monkeypatch.setattr(health, "ENGINE_WEDGE_LOAD_GRACE", 0)
    monkeypatch.setattr(health, "ENGINE_WEDGE_PROBE_SHARE_TTL", 0)
    monkeypatch.setattr(health, "_probe_unit_generation", probes.generation)
    monkeypatch.setattr(health, "_probe_unit_models", probes.models)
    monkeypatch.setattr(health, "_unit_busy", lambda node, port: False)


class TestEngineWedgeMediaRouting:

    def test_media_unit_judged_by_models_probe_only(self, monkeypatch):
        probes = _Probes()
        _wire(monkeypatch, [CHAT, MEDIA_IMG], probes)
        assert health.check_engine_wedge() is True
        st = _read("engine_wedge")
        assert st["wedged"] == [] and st["ok"] is True
        # The chat probe saw ONLY the chat unit…
        assert probes.gen_calls == [("192.0.2.1", 8000)]
        # …the models probe ONLY the media unit.
        assert probes.models_calls == [("192.0.2.4", 8001)]
        media_ok = [o for o in st["ok_units"] if o.get("kind") == "image"]
        assert media_ok and media_ok[0]["probe"] == "GET /v1/models"

    def test_wedged_media_declared_after_debounce_only(self, monkeypatch):
        probes = _Probes(models_ok=False, models_error="wedged")
        _wire(monkeypatch, [CHAT, MEDIA_VID], probes)
        # tick 1: debounced — not yet a wedge, stream stays green
        assert health.check_engine_wedge() is True
        st = _read("engine_wedge")
        assert st["wedged"] == []
        assert [c["unit"] for c in st["loading"]] == ["ltx-8002"]
        # tick 2 (threshold 2): declared wedged, stream fails
        assert health.check_engine_wedge() is False
        st = _read("engine_wedge")
        assert [w["unit"] for w in st["wedged"]] == ["ltx-8002"]
        assert st["wedged"][0]["kind"] == "video"
        assert "GET /v1/models" in st["wedged"][0]["message"]
        # across BOTH ticks, no generation request ever touched the
        # diffusion port — the wedge verdict came without a chat probe.
        assert ("192.0.2.4", 8002) not in probes.gen_calls

    def test_refused_media_is_down_not_wedge(self, monkeypatch):
        # F1 class: nothing listening. Recorded in `down`, never a wedge —
        # the generic keepalive/self-heal path owns a dead process, so the
        # wedge escalation never double-fires.
        probes = _Probes(models_ok=False, models_error="down")
        _wire(monkeypatch, [CHAT, MEDIA_IMG], probes)
        for _ in range(3):
            assert health.check_engine_wedge() is True
        st = _read("engine_wedge")
        assert st["wedged"] == []
        assert [d["unit"] for d in st["down"]] == ["flux-8001"]
        assert st["down"][0]["kind"] == "image"

    def test_streaks_are_per_unit(self, monkeypatch):
        # Chat wedges (generation stalls), media answers: only the chat
        # unit accrues strikes. Then the inverse.
        probes = _Probes(gen_ok=False)          # chat wedged, media ok
        _wire(monkeypatch, [CHAT, MEDIA_IMG], probes)
        assert health.check_engine_wedge() is True
        assert health.check_engine_wedge() is False
        st = _read("engine_wedge")
        assert [w["unit"] for w in st["wedged"]] == ["chat-8000"]
        assert [o["unit"] for o in st["ok_units"]] == ["flux-8001"]
        # media unit never inherited a strike from its sibling
        assert health._engine_wedge_units["flux-8001"]["consecutive_failures"] == 0

    def test_media_recovery_is_the_generic_relaunch(self, monkeypatch):
        # recover_engine_wedge consumes the wedged list; a media wedge
        # flows into it keyed by the media unit id (own cooldown/attempts),
        # with the same stop-then-up action — relaunch, nothing more.
        from hscc_daemon import recover
        probes = _Probes(models_ok=False, models_error="wedged")
        _wire(monkeypatch, [CHAT, MEDIA_VID], probes)
        health.check_engine_wedge()
        health.check_engine_wedge()
        stream = _read("engine_wedge")
        assert [w["unit"] for w in stream["wedged"]] == ["ltx-8002"]
        assert recover._unit_key(stream["wedged"][0]) == "ltx-8002"


class TestNoChatProbeReachesMedia:
    """The card's gate: 'no chat-probe path can reach a non-chat unit'."""

    def test_check_engine_wedge_generation_never_touches_media(self, monkeypatch):
        probes = _Probes(models_ok=False, models_error="wedged")
        _wire(monkeypatch, [CHAT, MEDIA_IMG, MEDIA_VID], probes)
        for _ in range(4):
            health.check_engine_wedge()
        assert all(c != ("192.0.2.4", 8001) and c != ("192.0.2.4", 8002)
                   for c in probes.gen_calls)

    def test_verify_chat_roundtrip_excuses_media_units(self, monkeypatch):
        import os as _os
        from hscc_daemon import verify
        calls = []

        def fake_probe(node, port, timeout=None, max_tokens=None):
            calls.append((node, port))
            return {"ok": True, "status": 200, "text": "ok", "error": ""}

        sj = {"version": 2, "units": [CHAT, MEDIA_IMG]}
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(sj, f)
            path = f.name
        # No autodown window / stay-down keys exist for this fake home:
        # _intentional_window_verdict reads state that _isolate_hscc keeps
        # empty → falsy, so probing runs for real.
        row = verify.check_chat_roundtrip(serving_path=path, probe=fake_probe)
        assert row["ok"] is True
        assert calls == [("192.0.2.1", 8000)], "chat probe must skip the media unit"
        _os.unlink(path)

    def test_lifecycle_serve_verify_uses_models_probe_for_media(self, monkeypatch):
        from hscc_daemon import lifecycle
        seen = {"gen": 0, "models": 0}

        def gen(node, port, timeout=None, max_tokens=None):
            seen["gen"] += 1
            return {"ok": False, "error": "wedged"}

        def models(node, port, timeout=None):
            seen["models"] += 1
            return {"ok": True, "status": 200, "error": ""}

        monkeypatch.setattr(health, "_probe_unit_generation", gen)
        monkeypatch.setattr(health, "_probe_unit_models", models)
        monkeypatch.setattr(lifecycle, "_registered_serving_unit",
                            lambda node, port: MEDIA_IMG)
        assert lifecycle._engine_serves("192.0.2.4", 8001, timeout=1) is True
        assert seen == {"gen": 0, "models": 1}
        # a chat unit keeps the streaming probe
        monkeypatch.setattr(lifecycle, "_registered_serving_unit",
                            lambda node, port: CHAT)
        assert lifecycle._engine_serves("192.0.2.1", 8000, timeout=1) is False
        assert seen == {"gen": 1, "models": 1}


# ── raw probe classification against REAL sockets ──────────────────────────

class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        mode = self.server.mode
        if mode == "serve":
            payload = json.dumps({"data": [{"id": "flux-klein-gen"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        elif mode == "garbage":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "6")
            self.end_headers()
            self.wfile.write(b"<html>")  # answered HTTP, unparseable body
        elif mode == "boom":
            self.send_error(503)         # HTTP answered with an error status
        elif mode == "stall":
            self.send_response(200)
            self.end_headers()
            time.sleep(3)                # longer than the 0.6 s probe bound

    def log_message(self, *a):
        pass


def _serve(mode):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.mode = mode
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


class TestProbeUnitModelsRealSockets:

    def test_answered_body_is_ok(self):
        srv, port = _serve("serve")
        try:
            assert health._probe_unit_models("127.0.0.1", port,
                                             timeout=2)["ok"] is True
        finally:
            srv.shutdown()

    def test_unparseable_body_is_wedged(self):
        srv, port = _serve("garbage")
        try:
            r = health._probe_unit_models("127.0.0.1", port, timeout=2)
            assert r["ok"] is False and r["error"] == "wedged"
        finally:
            srv.shutdown()

    def test_http_error_status_is_wedged_not_down(self):
        srv, port = _serve("boom")
        try:
            r = health._probe_unit_models("127.0.0.1", port, timeout=2)
            assert r["ok"] is False and r["error"] == "wedged"
            assert r["status"] == 503
        finally:
            srv.shutdown()

    def test_stalled_server_is_wedged(self):
        srv, port = _serve("stall")
        try:
            r = health._probe_unit_models("127.0.0.1", port, timeout=0.6)
            assert r["ok"] is False and r["error"] == "wedged"
        finally:
            srv.shutdown()

    def test_refused_port_is_down(self):
        # Bind and release: a port nothing listens on → ECONNREFUSED.
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        r = health._probe_unit_models("127.0.0.1", port, timeout=2)
        assert r["ok"] is False and r["error"] == "down"


class TestAliasCheckNeverDemandsChatAliasFromMedia:
    """unit_expected_aliases is chat-vocabulary (role aliases); asserted
    against a diffusion port it would warn on every healthy media unit —
    a chat expectation reaching a non-chat unit. Media expectation: EMPTY."""

    def test_uniform_pool_exempts_media(self):
        sd = {"version": 2, "uniform_pool": True, "units": [CHAT, MEDIA_IMG]}
        assert health.unit_expected_aliases(sd, MEDIA_IMG) == set()
        # chat units keep the uniform-pool pair
        assert health.unit_expected_aliases(sd, CHAT) == {
            "worker-model", "orchestrator-model"}

    def test_check_never_finds_a_media_unit_guilty(self):
        sd = {"version": 2, "uniform_pool": False, "units": [MEDIA_VID]}

        def probe(url, timeout=5):
            # a real diffusion server: answers with its concrete name only
            return {"ok": True, "models": ["ltx-video"], "error": ""}

        r = health.check_unit_serving_aliases(serving_data=sd, probe=probe)
        assert r["ok"] is True and r["findings"] == []
