"""End-to-end: the openai_compat plugin against the REAL hermes core ABC and
the REAL openai SDK, over the same fake /v1/videos server (card t_ec488ce3).

The stubbed suite (test_video_gen_openai_compat.py) proves the provider logic;
this file proves the two things stubs cannot: the plugin satisfies the real
``agent.video_gen_provider.VideoGenProvider`` ABC (instantiable — no unmet
abstractmethods — and its response dicts match the core response shape), and
the actual ``openai`` SDK speaks the fake server's create/poll/content wire.

Skips cleanly when hermes core or the openai SDK is not importable (e.g. a
stripped CI python) — the stubbed suite still runs everywhere.
"""

import sys
import threading

import pytest

from _video_plugin_harness import FAKE_MP4, make_handler, FakeSGLang, _PLUGIN_PATH  # noqa: F401

try:
    import openai  # noqa: F401
    from agent import video_gen_provider as core_vgp
    import httpx
    _CORE_OK = True
    _CORE_SKIP = ""
except Exception as exc:  # pragma: no cover - environment-dependent
    _CORE_OK = False
    _CORE_SKIP = f"hermes core or openai SDK not importable here: {exc}"

pytestmark = pytest.mark.skipif(not _CORE_OK, reason=_CORE_SKIP)


@pytest.fixture()
def real_fake_server():
    fake = FakeSGLang()
    from http.server import ThreadingHTTPServer
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(fake))
    srv.daemon_threads = True
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    fake.base_url = f"http://127.0.0.1:{srv.server_address[1]}/v1"
    try:
        yield fake
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=5)


@pytest.fixture()
def real_plugin(tmp_path, monkeypatch):
    """Import the plugin WITHOUT stubbing core — the real ABC and helpers load.
    Only the secret scope and config are redirected (no live credentials or
    operator config in a test; the config-resolution ladder is covered by the
    stubbed suite)."""
    monkeypatch.setenv("HSCC_PROXY_API_KEY", "sk-test-fake")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))  # cache/generated/videos lands here
    # t_56a587d0: HOME too — the fl2va proof gate reads
    # ~/.hscc/video_gen_fl2va_smoke.json, and this suite must neither read
    # nor grade itself against the OPERATOR's smoke records. Tests that want
    # an fl2va request to go out plant a record under this fake home.
    fake_home = tmp_path / "fake-home"
    (fake_home / ".hscc").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))
    import importlib.util
    spec = importlib.util.spec_from_file_location("hscc_openai_compat_real", _PLUGIN_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # 3.14 @dataclass resolves the class's string annotations through
    # sys.modules[cls.__module__] — register before exec (monkeypatch restores
    # the absence afterwards). Same reason hermes' own plugin loader registers.
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_config_block", lambda: {})
    return module


def test_plugin_satisfies_real_abc(real_plugin):
    p = real_plugin.OpenAICompatVideoGenProvider()
    assert isinstance(p, core_vgp.VideoGenProvider)
    caps = p.capabilities()
    assert set(caps["modalities"]) == {"text", "image"}
    assert "max_duration" not in caps and "min_duration" not in caps  # ruling Q5


def test_fake_harness_matches_real_sdk_signatures():
    """t_d1e65628: the stubbed suite's fake had ``create(..., reference_url,
    video_reference, **kw)`` — a surface the REAL 2.54.0 client never had —
    so the plugin's ``videos.create(video_reference=bytes)`` TypeError hid
    green through every stub run. Pin the two surfaces where this file's
    gate can see the real SDK: the fake may ONLY ever have exactly the real
    parameter names (no **kw — a VAR_KEYWORD on either side fails equality).
    """
    import inspect

    import openai
    from _video_plugin_harness import _make_openai_stub
    from openai.resources.videos import Videos

    def surface(fn):
        return {name: param.kind
                for name, param in inspect.signature(fn).parameters.items()
                if name != "self"}

    client = _make_openai_stub().OpenAI("sk-fake", "http://127.0.0.1:1/v1")
    assert surface(client.videos.create) == surface(Videos.create)
    assert surface(client.videos.retrieve) == surface(Videos.retrieve)
    assert surface(client.videos.download_content) == surface(Videos.download_content)
    assert surface(client.post) == surface(openai.OpenAI.post)


def test_real_sdk_round_trip_against_fake_server(real_plugin, real_fake_server, tmp_path):
    """openai.OpenAI(videos.create/retrieve/download_content) -> real provider
    -> saved MP4 under $HERMES_HOME/cache/videos/ — the whole client chain."""
    p = real_plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: real_fake_server.base_url
    p._poll_interval = lambda: 0.05

    res = p.generate("a corgi on a skateboard", model="Wan2.2-T2V-A14B",
                     duration=5, aspect_ratio="16:9", resolution="720p")
    assert res["success"] is True, res.get("error")
    assert res["provider"] == "openai_compat"
    # response shape == core success_response keys
    for key in ("success", "video", "model", "prompt", "modality", "aspect_ratio",
                "duration", "provider"):
        assert key in res, f"missing core response key: {key}"
    assert res["duration"] == 5
    # the MP4 really landed in the (redirected) hermes cache.
    # NOT `$HERMES_HOME/cache/videos` — generated deliverables live under
    # `cache/generated/<media>/` (agent/provider_media.py GENERATED_SUBDIR:
    # deliberately OUTSIDE the transient cache dir so the sweeper cannot delete
    # a deliverable), i.e. `cache/generated/videos/`. The old glob looked two
    # levels up and matched nothing, so this proved only that a save happened
    # somewhere.
    from pathlib import Path
    saved = list(Path(tmp_path, "cache", "generated", "videos").glob("openai_compat_*.mp4"))
    assert saved, "provider did not save the downloaded bytes via core save_bytes_video"
    assert saved[0].read_bytes() == FAKE_MP4
    # the SDK sent the bearer key on every hop
    assert real_fake_server.content_headers == ["Bearer sk-test-fake"]


def test_real_sdk_fl2va_sends_task_and_last_frame_via_extra_body(real_plugin, real_fake_server, tmp_path):
    """t_048064f7 against the REAL SDK: the shipped SDK takes no top-level
    extension kwargs (reference_url alone is a TypeError on 2.54.0), so a
    first+last request must go out with task_type=fl2va, last_frame_url and
    reference_url as form fields of the one multipart create the SDK emits.

    t_56a587d0: the request is UNLOCKED first with a passing smoke record in
    the fake home — belief alone now refuses (pinned in the stubbed suite)."""
    import fl2va_smoke
    fl2va_smoke.write_pass_record("MiniMax-H3", "fixture-node",
                                  root=str(tmp_path / "fake-home" / ".hscc"))
    p = real_plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: real_fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("cat pans to owl", model="MiniMax-H3",
                     image_url="https://example.org/first.png",
                     end_image_url="https://example.org/last.png")
    assert res["success"] is True, res.get("error")
    assert real_fake_server.create_multipart, "SDK sends the videos create as multipart"
    _ctype, raw = real_fake_server.create_multipart[-1]
    assert b'name="task_type"' in raw and b"fl2va" in raw
    assert b'name="last_frame_url"' in raw and b"https://example.org/last.png" in raw
    assert b'name="reference_url"' in raw and b"https://example.org/first.png" in raw


def _real_v2v_provider(real_plugin, real_fake_server):
    p = real_plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: real_fake_server.base_url
    p._poll_interval = lambda: 0.05
    return p


def _multipart_names(raw):
    import re as _re
    return {n.decode() for n in _re.findall(rb'\bname="([^"]+)"', raw)}


def test_real_http_clip_sends_video_url_and_v2v_as_form_fields(real_plugin, real_fake_server, tmp_path):
    p = _real_v2v_provider(real_plugin, real_fake_server)
    res = p.generate("restyle the clip", model="MiniMax-H3",
                     video_url="https://example.org/in.mp4")
    assert res["success"] is True, res.get("error")
    # The real create() forces multipart/form-data even without a file —
    # the fake server's strict face saw the WHOLE create as multipart.
    assert real_fake_server.create_multipart, "real create() is always multipart on 2.54.0"
    assert not real_fake_server.create_calls, "nothing went out as JSON"
    _ctype, raw = real_fake_server.create_multipart[-1]
    assert _multipart_names(raw) == {"prompt", "model", "size", "video_url", "task_type"}
    assert b"https://example.org/in.mp4" in raw and b"V2V" in raw
    assert b"video_reference" not in raw and b"video_path" not in raw


def test_real_data_url_clip_uploads_video_reference_part(real_plugin, real_fake_server, tmp_path):
    """data: clip, REAL SDK + client.post route: the bytes ride as a FILE
    part named video_reference (the pinned create_video form declares it),
    task_type=V2V as a form field, bearer key on the hop."""
    import base64
    p = _real_v2v_provider(real_plugin, real_fake_server)
    res = p.generate("restyle", model="MiniMax-H3",
                     video_url="data:video/mp4;base64," + base64.b64encode(FAKE_MP4).decode())
    assert res["success"] is True, res.get("error")
    _ctype, raw = real_fake_server.create_multipart[-1]
    names = _multipart_names(raw)
    assert {"prompt", "model", "task_type", "video_reference"} <= names
    assert b'name="video_reference"; filename="clip.mp4"' in raw
    assert b"Content-Type: video/mp4" in raw
    assert FAKE_MP4 in raw and b"V2V" in raw
    assert b"video_url" not in raw, "exactly ONE clip field (spec 3)"
    assert "Bearer sk-test-fake" in real_fake_server.auth_seen, "post() rides client auth"


def test_real_local_path_clip_uploads_bytes_never_the_path(real_plugin, real_fake_server, tmp_path):
    """local path clip, REAL SDK: bytes upload; the Hermes-side path never
    reaches the wire (video_path means a path ON the serving node)."""
    clip = tmp_path / "in.mp4"
    clip.write_bytes(FAKE_MP4)
    p = _real_v2v_provider(real_plugin, real_fake_server)
    res = p.generate("restyle", model="MiniMax-H3", video_url=str(clip))
    assert res["success"] is True, res.get("error")
    _ctype, raw = real_fake_server.create_multipart[-1]
    assert b'name="video_reference"; filename="clip.mp4"' in raw
    assert FAKE_MP4 in raw and b"V2V" in raw
    assert str(clip).encode() not in raw and b"video_path" not in raw
    # lifecycle: the cast Video from client.post polled to terminal through
    # the SDK retrieve, and the content download used the bearer key.
    assert real_fake_server.content_headers == ["Bearer sk-test-fake"]
    from pathlib import Path
    assert list(Path(tmp_path, "cache", "generated", "videos").glob("openai_compat_*.mp4"))


def test_real_sdk_relative_url_download_uses_core_save_url(real_plugin, real_fake_server, tmp_path):
    """mode=url: the completed job hands a root-relative content URL; core
    save_url(trusted_origin) must fetch it from the fake proxy and save."""
    real_fake_server.mode = "url"
    p = real_plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: real_fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("relative url cat", model="Wan2.2-T2V-A14B")
    assert res["success"] is True, res.get("error")
    from pathlib import Path
    assert list(Path(tmp_path, "cache", "generated", "videos").glob("openai_compat_*.mp4"))
    assert real_fake_server.content_headers == ["Bearer sk-test-fake"]


def test_core_registry_accepts_the_plugin(real_plugin):
    """ctx.register_video_gen_provider's contract end-to-end: the instance the
    plugin registers passes the registry's isinstance gate (what
    PluginContext._register_scoped_provider enforces at load time)."""
    registered = []

    class _Ctx:
        def register_video_gen_provider(self, provider):
            assert isinstance(provider, core_vgp.VideoGenProvider)
            registered.append(provider)

    real_plugin.register(_Ctx())
    assert len(registered) == 1 and registered[0].name == "openai_compat"


def test_real_sdk_scalar_extra_body_stays_one_form_field(real_plugin, real_fake_server, tmp_path):
    """t_11753ae4 mechanism control, GREEN: the scalar extension fields the
    09a/09b routes ship DO survive the real create()'s forced multipart —
    each lands as exactly one form field under its own name. This is what
    makes the ref2va failure below a SHAPE problem and not 'the SDK cannot
    carry extension fields', and it is why the 09a/09b e2e arms were green
    while the conditions route never was: they only ever ship scalars.

    Proven here rather than asserted: seed/negative_prompt ride extra_body
    on the fl2va pair, and both must appear as plain single fields.

    t_56a587d0: the request is UNLOCKED first with a passing smoke record in
    the fake home — belief alone now refuses (pinned in the stubbed suite)."""
    import fl2va_smoke
    fl2va_smoke.write_pass_record("MiniMax-H3", "fixture-node",
                                  root=str(tmp_path / "fake-home" / ".hscc"))
    p = real_plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: real_fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("cat pans to owl", model="MiniMax-H3",
                     image_url="https://example.org/first.png",
                     end_image_url="https://example.org/last.png",
                     seed=7, negative_prompt="blurry")
    assert res["success"] is True, res.get("error")
    _ctype, raw = real_fake_server.create_multipart[-1]
    names = _multipart_names(raw)
    assert {"task_type", "last_frame_url", "reference_url", "seed",
            "negative_prompt"} <= names, names
    for scalar in (b'name="seed"', b'name="negative_prompt"'):
        assert raw.count(scalar) == 1, f"{scalar!r} must be ONE field, not exploded"


def test_real_sdk_ref2va_conditions_reach_the_server(real_plugin, real_fake_server, tmp_path):
    """MEDIA-09c against the REAL SDK: the max declared envelope (2 images +
    1 video + 1 audio) plus the -1 keyframe must reach the server as the
    docs' task/conditions PAIR — a conditions list of per-object entries —
    exactly as the 90 stubbed cases assert it does over JSON.

    This is the arm the parent card's e2e leg never had, and the reason the
    route shipped green without ever having been put on a real wire.
    t_66a388b7 fixed the route: the pair now ships as the docs §4 JSON
    create via _create_json, and this arm is what that fix turns green —
    the strict xfail pin was deleted at the green, per the pin's rule.

    t_56a587d0: the request is UNLOCKED first with a passing smoke record in
    the fake home — the -1 keyframe makes this an fl2va-bearing request, and
    belief alone now refuses (pinned in the stubbed suite)."""
    import fl2va_smoke
    from _video_plugin_harness import _unknown_conditions
    fl2va_smoke.write_pass_record("MiniMax-H3", "fixture-node",
                                  root=str(tmp_path / "fake-home" / ".hscc"))

    p = real_plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: real_fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("restyle", model="MiniMax-H3",
                     reference_image_urls=["https://example.org/a.png",
                                           "https://example.org/b.png"],
                     reference_video_urls=["https://example.org/clip.mp4"],
                     reference_audio_urls=["https://example.org/voice.wav"],
                     end_image_url="https://example.org/last.png")
    assert res["success"] is True, res.get("error")

    # Whatever create() chose to send, the server must be able to re-read
    # the pair in the shape the H3 pipeline declares — that is the only
    # contract that matters on a real wire, and it is transport-agnostic.
    bodies = list(real_fake_server.create_calls)
    for _ctype, raw in real_fake_server.create_multipart:
        bodies.append(_reassemble_conditions_form(raw))
    assert bodies, "the create never reached the fake server at all"
    for body in bodies:
        assert _unknown_conditions(body) is None, (
            f"the server cannot read the shipped pair: {body}")


def _reassemble_conditions_form(raw):
    """Best-effort re-parse of a multipart create back into the JSON body a
    server would build, so the same `_unknown_conditions` gate judges BOTH
    transports. Recognises the flat scalar fields, the SDK's exploded
    `name[][key]` list-of-objects form, and a JSON-string `conditions`."""
    import json
    import re

    text = raw.decode("utf-8", "replace")
    parts = re.findall(
        r'name="([^"]+)"(?:; filename="[^"]*")?\r\n\r\n(.*?)\r\n?--', text, re.S)
    body = {}
    for name, value in parts:
        exploded = re.fullmatch(r"(.+)\[\]\[(.+)\]", name)
        if exploded:
            base, key = exploded.groups()
            body.setdefault(base, []).append({key: value})
        elif name in ("conditions", "diffusers_kwargs"):
            try:
                body[name] = json.loads(value)
            except ValueError:
                body[name] = value
        else:
            body[name] = value
    # Merge the SDK's per-key groups back into objects positionally — the
    # most generous reading a server could make of that shape.
    conds = body.get("conditions")
    if isinstance(conds, list) and conds and all(isinstance(c, dict) for c in conds):
        merged = []
        for c in conds:
            if not merged or set(merged[-1]) & set(c):
                merged.append(dict(c))
            else:
                merged[-1].update(c)
        body["conditions"] = merged
    return body


def test_real_httpx_client_close_is_invoked(real_plugin, real_fake_server, monkeypatch):
    """The provider closes its SDK client in finally (no socket leak per call)."""
    closed = {"n": 0}
    real_client = openai.OpenAI

    class WatchingClient(real_client):
        def close(self_inner):
            closed["n"] += 1
            super().close()

    # The plugin imports openai lazily inside generate(); patch the package
    # attribute so its `import openai` sees the watching class.
    monkeypatch.setattr(openai, "OpenAI", WatchingClient)
    p = real_plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: real_fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("closing cat", model="Wan2.2-T2V-A14B")
    assert res["success"] is True
    assert closed["n"] == 1
