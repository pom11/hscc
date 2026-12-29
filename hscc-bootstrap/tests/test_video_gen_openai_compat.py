"""openai_compat video-gen provider — contract tests against a fake server.

Card t_ec488ce3 (media M6). The fixture lifecycle mirrors
docs/design/media-serving.md §2 (POST /v1/videos -> queued -> poll
GET /v1/videos/{id} -> completed -> GET /v1/videos/{id}/content) and pins the
operator ruling §8 Q5: the client carries NO deadline and NO size/seconds
caps — the ~5 s polling interval is the only pacing rule. Everything here runs
against a fake stdlib server (operator ruling: no live media units in tests).
"""

import base64
import time

import pytest

from _video_plugin_harness import (  # noqa: F401  — fixtures + helpers
    FAKE_MP4, fake_server, fl2va_smoke_record, last_form_body, plugin, set_cfg, set_key)

KEY = "sk-fake-proxy-master-key"


# ── identity / availability ──────────────────────────────────────────────────

def test_provider_name_matches_config_key(plugin):
    """video_gen.provider: openai_compat must resolve to this provider."""
    p = plugin.OpenAICompatVideoGenProvider()
    assert p.name == "openai_compat"


def test_is_available_false_without_any_key(plugin):
    """No key anywhere => not available (the registry's auto-select rule)."""
    p = plugin.OpenAICompatVideoGenProvider()
    assert p.is_available() is False


def test_is_available_true_with_proxy_key_env(plugin):
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    assert p.is_available() is True


def test_is_available_true_with_key_env_indirection(plugin):
    """api_key_env names the variable holding the bearer, so a fleet can reuse
    its existing proxy-key variable name instead of duplicating the value."""
    set_cfg(openai_compat={"api_key_env": "LITELLM_MASTER_KEY"})
    set_key(LITELLM_MASTER_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    assert p.is_available() is True


def test_is_available_never_raises(plugin, monkeypatch):
    """Picker contract: is_available() must not raise (CatalogProviderBase) —
    patch the binding the plugin actually imported, not the stub class."""
    def boom(name, default=""):
        raise RuntimeError("scope exploded")

    monkeypatch.setattr(plugin, "get_secret_str", boom)
    p = plugin.OpenAICompatVideoGenProvider()
    assert p.is_available() is False


# ── model / base-url resolution ──────────────────────────────────────────────

def test_default_model_is_ruled_first_tier(plugin):
    """§8 Q1 ruling: the video tier is Wan2.2-T2V-A14B — the concrete alias the
    fleet template will serve. Sent verbatim; no renaming."""
    p = plugin.OpenAICompatVideoGenProvider()
    assert p.default_model() == "Wan2.2-T2V-A14B"


def test_config_model_overrides_and_is_sent_verbatim(plugin, fake_server):
    set_key(HSCC_PROXY_API_KEY=KEY)
    set_cfg(model="video-top")  # video_gen.model (top-level, tool-preferred)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    res = p.generate("a cat", model=p.default_model())
    assert res["success"] is True
    assert last_form_body(fake_server)["model"] == "video-top"


def test_provider_scoped_model_used_when_top_level_absent(plugin):
    set_cfg(openai_compat={"model": "my-cool-model"})
    p = plugin.OpenAICompatVideoGenProvider()
    assert p.default_model() == "my-cool-model"


def test_base_url_default_is_the_proxy(plugin):
    """Media-serving §7: clients talk to the proxy at :4000, never a node."""
    p = plugin.OpenAICompatVideoGenProvider()
    assert p._base_url().endswith(":4000/v1")


def test_base_url_env_then_config(plugin, monkeypatch):
    monkeypatch.setenv("HSCC_VIDEO_BASE_URL", "http://10.0.0.x:4000/v1")
    p = plugin.OpenAICompatVideoGenProvider()
    assert p._base_url() == "http://10.0.0.x:4000/v1"
    monkeypatch.delenv("HSCC_VIDEO_BASE_URL")
    set_cfg(openai_compat={"base_url": "http://10.0.0.x:4000/v1/"})
    assert p._base_url() == "http://10.0.0.x:4000/v1"  # trailing slash normalized


# ── job lifecycle (the M0 §2 contract) ───────────────────────────────────────

def test_generate_happy_path_polls_to_completed_and_downloads(plugin, fake_server):
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05  # pacing is contract; speed is test time
    res = p.generate("a cat surfing", model="Wan2.2-T2V-A14B")

    assert res["success"] is True, res
    assert res["provider"] == "openai_compat"
    assert res["model"] == "Wan2.2-T2V-A14B"
    assert res["modality"] == "text"
    assert res["job_id"] == "job1"
    # created once, polled at least once, content fetched once — the full §2 chain
    assert len(fake_server.create_multipart) == 1  # a faithful create() is form, never JSON
    assert fake_server.poll_count >= 1
    assert fake_server.content_headers == [f"Bearer {KEY}"]
    # every request carried the bearer (proxy auth posture, §7)
    assert f"Bearer {KEY}" in fake_server.auth_seen


def test_create_body_carries_openai_video_fields(plugin, fake_server):
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("a cat", model="Wan2.2-T2V-A14B", duration=5,
                     aspect_ratio="16:9", resolution="720p", seed=42,
                     negative_prompt="blur")
    assert res["success"] is True
    body = last_form_body(fake_server)
    assert body["prompt"] == "a cat"
    assert body["model"] == "Wan2.2-T2V-A14B"
    assert body["seconds"] == "5"            # OpenAI video API: seconds is a string
    assert body["size"] == "1280x720"        # tier x ratio
    assert body["seed"] == "42"              # form fields arrive as STRINGS — the
    assert body["negative_prompt"] == "blur" # server coerces to the declared Form type


def test_relative_content_url_resolves_against_base(plugin, fake_server):
    """§2 'b64_json/url exactness': SGLang returns RELATIVE /v1/videos/<id>/content;
    the client resolves it against the configured base (proxy-side resolution)."""
    fake_server.mode = "url"
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("a cat", model="Wan2.2-T2V-A14B")
    assert res["success"] is True
    # saved via provider_media.save_url with trusted_origin (the URL was built
    # from the operator's own base_url — LAN proxy must not trip the SSRF gate)
    url_calls = [c for c in _pcalls() if c[0] == "url"]
    assert url_calls, "save_url_video was not used"
    _, kind, url, headers, trusted = url_calls[-1]
    assert url == fake_server.base_url + "/videos/job1/content"
    assert trusted is True
    assert headers == {"Authorization": f"Bearer {KEY}"}


def test_download_endpoint_used_when_no_delivery_url(plugin, fake_server):
    """Default fake: completed job has no data[] -> GET /v1/videos/{id}/content."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("a cat", model="Wan2.2-T2V-A14B")
    assert res["success"] is True
    bytes_calls = [c for c in _pcalls() if c[0] == "bytes"]
    assert bytes_calls and bytes_calls[-1][2] == len(FAKE_MP4)


def _pcalls():
    import _video_plugin_harness as h
    return h._ProviderMedia.calls


# ── failure paths ────────────────────────────────────────────────────────────

def test_failed_job_surfaces_server_error(plugin, fake_server):
    fake_server.mode = "fail"
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("a cat", model="Wan2.2-T2V-A14B")
    assert res["success"] is False
    assert res["error_type"] == "job_failed"
    assert "denoise OOM" in res["error"]


def test_poll_404_fails_fast_job_gone(plugin, fake_server):
    """Job stores are process-local (§2): a 404 mid-poll means the unit
    restarted and the job is dead — poll a ghost forever would be the bug."""
    fake_server.mode = "poll404"
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    t0 = time.monotonic()
    res = p.generate("a cat", model="Wan2.2-T2V-A14B")
    assert res["success"] is False
    assert res["error_type"] == "job_failed"
    assert "re-submit" in res["error"]
    assert time.monotonic() - t0 < 5  # failed fast, did not keep polling


def test_create_400_reported_as_api_error(plugin, fake_server):
    """A size the model does not support is the SERVER's 400 (no client caps) —
    the provider surfaces it, it does not clamp or retry."""
    fake_server.mode = "create400"
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    res = p.generate("a cat", model="Wan2.2-T2V-A14B")
    assert res["success"] is False
    assert res["error_type"] == "api_error"
    assert "Invalid size" in res["error"]


def test_missing_key_is_missing_credentials(plugin, fake_server):
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    res = p.generate("a cat", model="Wan2.2-T2V-A14B")
    assert res["success"] is False
    assert res["error_type"] == "missing_credentials"


def test_empty_prompt_invalid_request(plugin):
    p = plugin.OpenAICompatVideoGenProvider()
    res = p.generate("   ")
    assert res["success"] is False
    assert res["error_type"] == "invalid_request"


# ── ruling Q5: pacing only, no deadline, no caps ─────────────────────────────

def test_default_poll_interval_is_five_seconds(plugin):
    p = plugin.OpenAICompatVideoGenProvider()
    assert p._poll_interval() == 5.0


def test_poll_interval_config_and_env_override(plugin, monkeypatch):
    set_cfg(openai_compat={"poll_interval_s": 2.5})
    p = plugin.OpenAICompatVideoGenProvider()
    assert p._poll_interval() == 2.5
    monkeypatch.setenv("HSCC_VIDEO_POLL_INTERVAL_S", "1")
    assert p._poll_interval() == 1.0
    monkeypatch.setenv("HSCC_VIDEO_POLL_INTERVAL_S", "junk")
    assert p._poll_interval() == 5.0  # junk falls back to the default


def test_long_running_job_keeps_polling_without_deadline(plugin, fake_server, monkeypatch):
    """§8 Q5: the client polls until terminal. Feed 6 'in_progress' polls
    (~30 s of job time at the real 5 s pacing) and assert success — with the
    deleted 1800 s deadline this shape of job is exactly what must NOT fail."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.02
    n_progress = 6

    def status_for(n):
        return ("completed", None) if n > n_progress else ("in_progress", None)

    monkeypatch.setattr(fake_server, "status_for", status_for)
    res = p.generate("a long cat", model="Wan2.2-T2V-A14B")
    assert res["success"] is True
    assert fake_server.poll_count == n_progress + 1  # polls 1..n stay in_progress, n+1 completes


def test_no_duration_bounds_in_capabilities(plugin):
    """The dynamic video_generate schema clamps duration ONLY when both
    min_duration+max_duration are present; Q5 forbids shipping them."""
    caps = plugin.OpenAICompatVideoGenProvider().capabilities()
    assert "max_duration" not in caps
    assert "min_duration" not in caps


def test_unknown_resolution_sends_no_size(plugin, fake_server):
    """Tier defaults are defaults, not ceilings: an unmapped tier omits size and
    the server applies its own default."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("a cat", model="Wan2.2-T2V-A14B", resolution="4K")
    assert res["success"] is True
    assert "size" not in last_form_body(fake_server)


# ── image-to-video routing (reference_url vs input_reference) ───────────────

def test_http_image_routes_as_reference_url(plugin, fake_server):
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("animate this", model="Wan2.2-T2V-A14B",
                     image_url="https://example.org/frame.png")
    assert res["success"] is True
    assert res["modality"] == "image"
    assert last_form_body(fake_server)["reference_url"] == "https://example.org/frame.png"


def test_data_url_image_routes_as_input_reference_bytes(plugin, fake_server):
    """The tool's confinement chokepoint hands non-local backends data: URLs —
    decode to bytes and POST as multipart input_reference."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    b64 = base64.b64encode(b"png-bytes").decode()
    res = p.generate("animate this", model="Wan2.2-T2V-A14B",
                     image_url=f"data:image/png;base64,{b64}")
    assert res["success"] is True
    assert fake_server.create_multipart, "expected a multipart create"
    ctype, raw = fake_server.create_multipart[-1]
    assert "multipart/form-data" in ctype
    assert b"input_reference" in raw and b"png-bytes" in raw


def test_single_reference_image_routes_as_first_frame(plugin, fake_server):
    """The single-image legacy path through the reference LIST: ONE item,
    the model advertises the door (t_192df7a6), and it rides the
    first-frame slot — reference_url, NO task/conditions pair. Unchanged
    by the conditions route (t_69b3aa69 acceptance c)."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    set_cfg(openai_compat={"models": {"Wan2.2-T2V-A14B":
                                      {"capabilities": {"max_reference_images": 1}}}})
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("animate", model="Wan2.2-T2V-A14B",
                     reference_image_urls=["https://example.org/a.png"])
    assert res["success"] is True
    body = last_form_body(fake_server)
    assert body["reference_url"] == "https://example.org/a.png"
    assert "task" not in body and "conditions" not in body


def test_reference_image_urls_beyond_advertised_max_are_refused(plugin, fake_server):
    """Refuse, never drop: the old law kept only the first of a 2-list on a
    model advertising 0. Per-model caps replace it — 2 given, 0 advertised."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("animate", model="Wan2.2-T2V-A14B",
                     reference_image_urls=["https://example.org/a.png",
                                           "https://example.org/b.png"])
    assert res["success"] is False
    assert res["error_type"] == "invalid_request"
    assert "reference_image_urls" in res["error"]
    assert not fake_server.create_calls and not fake_server.create_multipart  # nothing may reach the server


# ── per-model capabilities (t_192df7a6) ──────────────────────────────────────

REF_GATE_KEYS = ("max_reference_images", "max_reference_videos", "max_reference_audios")


def test_capabilities_carry_the_tool_gate_keys_per_model(plugin):
    """The video_generate tool gates reference_*_urls on EXACTLY these
    capabilities keys (its _REFERENCE_ARGS table — audio is PLURAL there).
    All of them are present, 0, for the configured default model."""
    p = plugin.OpenAICompatVideoGenProvider()
    caps = p.capabilities()
    for key in REF_GATE_KEYS:
        assert caps[key] == 0, f"default model must advertise {key}=0, got {caps[key]!r}"
    assert caps["supports_keyframes"] is False


def test_tool_gate_triple_pinned(plugin):
    """The gate triple (tool arg, capability key) as read from
    tools/video_generation_tool.py _REFERENCE_ARGS — if upstream renames a
    key, THIS test is where the drift surfaces. The single-family-table
    merge (media-combine) retired the dataclass, so the pin is the shipped
    values themselves plus their presence in every model view."""
    gate = {"reference_image_urls": "max_reference_images",
            "reference_video_urls": "max_reference_videos",
            "reference_audio_urls": "max_reference_audios"}
    minimax = plugin._MODEL_CAPS["minimaxh3"]
    assert {minimax[k] for k in gate.values()} == {2, 1, 1}
    assert "supports_keyframes" not in minimax  # merged table spells fl2va; key retired
    base = plugin._base_capabilities()
    for key in gate.values():
        assert key in base, f"gate key {key!r} lost from the capabilities surface"
    assert "supports_keyframes" in base


def test_minimax_preset_is_queryable_per_model(plugin):
    """Card c values ship for MiniMax-H3 ref2va without any config: 2
    keyframe images, 1 reference video, 1 reference audio, keyframes yes —
    plus the shipped flat ``video_input`` spec (t_53172652)."""
    p = plugin.OpenAICompatVideoGenProvider()
    view = p.model_capabilities("MiniMax-H3")
    assert {k: view[k] for k in REF_GATE_KEYS} == {
        "max_reference_images": 2, "max_reference_videos": 1,
        "max_reference_audios": 1}
    assert view["supports_fl2va"] is True
    assert view["video_input"] == {
        "params": ["duration", "resolution", "negative_prompt", "seed"],
        "resolutions": ["768p"],
        "note": "edit/restyle a source clip",
        "task_types": ["V2V"]}
    # An unregistered model id stays refuse-closed at the all-zero default.
    other = p.model_capabilities("SomeOtherModel")
    assert all(other[k] == 0 for k in REF_GATE_KEYS)
    assert other["supports_fl2va"] is False
    assert "video_input" not in other


def test_capabilities_follow_the_configured_model(plugin):
    """capabilities() resolves against the configured model, so a fleet
    serving MiniMax-H3 advertises the ref2va envelope, Wan2.2 does not."""
    set_cfg(model="MiniMax-H3")
    p = plugin.OpenAICompatVideoGenProvider()
    caps = p.capabilities()
    assert (caps["max_reference_images"], caps["max_reference_videos"],
            caps["max_reference_audios"]) == (2, 1, 1)
    assert caps["supports_fl2va"] is True


def test_config_models_block_overrides_the_preset(plugin):
    """`video_gen.openai_compat.models.<id>.capabilities` raises (or clamps,
    negatives to 0) the shipped preset — config is the operator's authority
    over a served variant."""
    set_cfg(openai_compat={"models": {
        "MiniMax-H3": {"capabilities": {
            "max_reference_images": 4, "max_reference_audios": -2,
            "supports_keyframes": "false", "bogus_key": 7, "not_a_number": "x"}}}})
    p = plugin.OpenAICompatVideoGenProvider()
    view = p.model_capabilities("MiniMax-H3")
    assert view["max_reference_images"] == 4            # config raises
    assert view["max_reference_videos"] == 1            # preset kept
    assert view["max_reference_audios"] == 0            # negative clamps to 0


def test_generate_rejects_video_audio_refs_the_model_does_not_take(plugin, fake_server):
    """reference_video_urls / reference_audio_urls arrive as known kwargs
    (ABC contract). On a model advertising 0 they are refused, not swallowed
    by **kwargs as before."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("animate", model="Wan2.2-T2V-A14B",
                     reference_video_urls=["https://example.org/clip.mp4"])
    assert res["success"] is False and res["error_type"] == "invalid_request"
    assert "reference_video_urls" in res["error"]
    res = p.generate("animate", model="Wan2.2-T2V-A14B",
                     reference_audio_urls=["https://example.org/voice.wav"])
    assert res["success"] is False and res["error_type"] == "invalid_request"
    assert "reference_audio_urls" in res["error"]
    assert not fake_server.create_calls and not fake_server.create_multipart  # nothing may reach the server on either transport


# ── multi-reference conditions route (t_69b3aa69, MEDIA-09c) ────────────────
# refs beyond a single image ship as the MiniMax-H3 ref2va pair —
# task="ref2va" + conditions=[{type,uri,role[,frame_index]}] — through
# extra_body (fake-server gate _unknown_conditions is the strict face). The
# old 'advertised but not yet expressible' not_implemented ladder is GONE:
# what a model advertises is now what this client puts on the wire.

def _conds_provider(plugin, fake_server):
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    return p


def test_ref2va_conditions_payload_ships(plugin, fake_server):
    """AC1 (max declared envelope 2/1/1): 2 image refs + 1 video + 1 audio
    => task=ref2va + the conditions list, in the docs' shape and order
    (reference kinds image/video/audio). NOT the decomposer-shorthand
    {reference_images: [...]} dict — the H3 pipeline reads a list."""
    p = _conds_provider(plugin, fake_server)
    res = p.generate("restyle", model="MiniMax-H3",
                     reference_image_urls=["https://example.org/a.png",
                                           "https://example.org/b.png"],
                     reference_video_urls=["https://example.org/clip.mp4"],
                     reference_audio_urls=["https://example.org/voice.wav"])
    assert res["success"] is True, res.get("error")
    body = fake_server.create_calls[-1]
    assert body["task"] == "ref2va"
    assert body["conditions"] == [
        {"type": "image", "uri": "https://example.org/a.png", "role": "reference"},
        {"type": "image", "uri": "https://example.org/b.png", "role": "reference"},
        {"type": "video", "uri": "https://example.org/clip.mp4", "role": "reference"},
        {"type": "audio", "uri": "https://example.org/voice.wav", "role": "reference"},
    ]
    # One task plane per request: the generic enum and the 09a second-frame
    # field never co-fire with the MiniMax pair.
    assert "task_type" not in body and "last_frame_url" not in body
    assert "reference_url" not in body  # first-frame slot stays empty


def test_ref2va_three_image_refs_refused_by_the_gate(plugin, fake_server):
    """The card's literal '3 image refs' arm: the reviewed 2/1/1 preset
    (parent t_192df7a6 — >2 is 'undocumented upstream') gates it out
    BEFORE the wire. Acceptance note: raising the preset is a table/
    config one-liner; the client never ships what it does not advertise."""
    p = _conds_provider(plugin, fake_server)
    res = p.generate("restyle", model="MiniMax-H3",
                     reference_image_urls=[f"https://example.org/{n}.png" for n in "abc"],
                     reference_video_urls=["https://example.org/clip.mp4"],
                     reference_audio_urls=["https://example.org/voice.wav"])
    assert res["success"] is False and res["error_type"] == "invalid_request"
    assert "reference_image_urls" in res["error"] and "at most 2" in res["error"]
    assert not fake_server.create_calls and not fake_server.create_multipart  # nothing may reach the server on either transport


def test_ref2va_hybrid_carries_the_last_keyframe(plugin, fake_server, tmp_path):
    """Docs §2 hybrid row: a ref2va request may carry the ordered fl2va
    keyframes alongside >=1 reference — end_image_url ships as
    {type: image, role: keyframe, frame_index: -1} after the references,
    and 09a's top-level last_frame_url / task_type=fl2va never appear."""
    fl2va_smoke_record(tmp_path, "MiniMax-H3", status="pass")
    p = _conds_provider(plugin, fake_server)
    res = p.generate("cut to", model="MiniMax-H3",
                     reference_audio_urls=["https://example.org/voice.wav"],
                     end_image_url="https://example.org/last.png")
    assert res["success"] is True, res.get("error")
    body = fake_server.create_calls[-1]
    assert body["task"] == "ref2va"
    assert body["conditions"] == [
        {"type": "audio", "uri": "https://example.org/voice.wav", "role": "reference"},
        {"type": "image", "uri": "https://example.org/last.png",
         "role": "keyframe", "frame_index": -1},
    ]
    assert "last_frame_url" not in body and "task_type" not in body


def test_ref2va_keyframe_obeys_the_proof_gate(plugin, fake_server):
    """A last keyframe beside references is the same unproven feature as the
    plain fl2va task: without a grant or a passing smoke it is refused at use,
    so the conditions route is no way around the gate."""
    p = _conds_provider(plugin, fake_server)
    res = p.generate("cut to", model="MiniMax-H3",
                     reference_audio_urls=["https://example.org/voice.wav"],
                     end_image_url="https://example.org/last.png")
    assert res["success"] is False and res["error_type"] == "not_implemented"
    assert "NOT PROVEN" in res["error"]
    assert not fake_server.create_calls and not fake_server.create_multipart


def test_ref2va_keyframe_needs_the_fl2va_grant(plugin, fake_server):
    """09a law extended to the hybrid: an operator fl2va denial (licence
    gate) kills the keyframe condition at request time too, naming the
    fix — not just the 09a fl2va task route."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    set_cfg(openai_compat={"models": {"minimax-h3-eu-edge":
                                      {"capabilities": {"supports_fl2va": False}}}})
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("cut to", model="minimax-h3-eu-edge",
                     reference_audio_urls=["https://example.org/voice.wav"],
                     end_image_url="https://example.org/last.png")
    assert res["success"] is False and res["error_type"] == "invalid_request"
    assert "fl2va" in res["error"]
    assert not fake_server.create_calls and not fake_server.create_multipart  # nothing may reach the server on either transport


def test_ref2va_rejects_data_or_local_reference(plugin, fake_server):
    """A conditions entry rides a URI the SERVER fetches — a data:/local
    value has no conditions wire form (the SDK's single file part is the
    first-frame slot). Refused with the fix, never inlined, never dropped."""
    p = _conds_provider(plugin, fake_server)
    res = p.generate("restyle", model="MiniMax-H3",
                     reference_image_urls=["https://example.org/a.png"],
                     reference_audio_urls=["/srv/secrets/voice.wav"])
    assert res["success"] is False and res["error_type"] == "not_implemented"
    assert "reference_audio_urls" in res["error"] and "http" in res["error"]
    res = p.generate("restyle", model="MiniMax-H3",
                     reference_image_urls=["https://example.org/a.png",
                                           "data:image/png;base64,AAAA"],
                     )
    assert res["success"] is False and res["error_type"] == "not_implemented"
    assert not fake_server.create_calls and not fake_server.create_multipart  # nothing may reach the server on either transport


def test_ref2va_rejects_data_url_last_keyframe(plugin, fake_server):
    """The 09a http(s)-only keyframe rule carries over to the conditions
    route — the keyframe is a URI there too."""
    p = _conds_provider(plugin, fake_server)
    res = p.generate("cut to", model="MiniMax-H3",
                     reference_audio_urls=["https://example.org/voice.wav"],
                     end_image_url="data:image/png;base64,AAAA")
    assert res["success"] is False and res["error_type"] == "not_implemented"
    assert "end_image_url" in res["error"]
    assert not fake_server.create_calls and not fake_server.create_multipart  # nothing may reach the server on either transport


def test_conditions_and_clip_are_two_video_doors(plugin, fake_server):
    """video_url (generic clip field) + beyond-single refs: REFUSED — the
    H3 server does not lower the generic video fields into reference
    conditions (cookbook V2V row), so shipping both would send a reference
    the pipeline silently ignores. The reviewed single-image-ref + clip
    V2V row above stays the one supported clip shape."""
    p = _conds_provider(plugin, fake_server)
    res = p.generate("restyle neon", model="MiniMax-H3",
                     reference_image_urls=["https://example.org/a.png",
                                           "https://example.org/b.png"],
                     video_url="https://example.org/clip.mp4")
    assert res["success"] is False and res["error_type"] == "invalid_request"
    assert "video_url" in res["error"]
    assert not fake_server.create_calls and not fake_server.create_multipart


def test_conditions_route_needs_a_declared_conditions_task(plugin, fake_server):
    """Step-4 arm: an operator config raises max_reference_* on a family
    with NO conditions_task — the 2-ref request is refused naming the
    model and the missing key, never guessed onto the wire."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    set_cfg(openai_compat={"models": {"SomeOtherModel":
                                      {"capabilities": {"max_reference_images": 2}}}})
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("animate", model="SomeOtherModel",
                     reference_image_urls=["https://example.org/a.png",
                                           "https://example.org/b.png"])
    assert res["success"] is False and res["error_type"] == "invalid_request"
    assert "SomeOtherModel" in res["error"] and "conditions_task" in res["error"]
    assert not fake_server.create_calls and not fake_server.create_multipart  # nothing may reach the server on either transport


def test_config_can_grant_conditions_task_per_id(plugin, fake_server):
    """Escape hatch symmetry: an operator who ships a server that declares
    the H3-shaped pair on ANOTHER served id gets the same route — the
    route is capability-driven, not a MiniMax if-branch."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    set_cfg(openai_compat={"models": {"my-served-ref-model": {"capabilities": {
        "max_reference_images": 2, "max_reference_videos": 1,
        "conditions_task": "ref2va"}}}})
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("animate", model="my-served-ref-model",
                     reference_image_urls=["https://example.org/a.png",
                                           "https://example.org/b.png"],
                     reference_video_urls=["https://example.org/clip.mp4"])
    assert res["success"] is True, res.get("error")
    body = fake_server.create_calls[-1]
    assert body["task"] == "ref2va" and len(body["conditions"]) == 3


def test_audio_url_is_refused_not_dropped(plugin, fake_server):
    """Card refusal (a): the tool gates audio_url on an audio_input spec we
    never declare — the provider-side re-check refuses with the exact card
    text rather than let it ride **kwargs into a silent drop."""
    p = _conds_provider(plugin, fake_server)
    res = p.generate("speak", model="MiniMax-H3",
                     audio_url="https://example.org/voice.wav")
    assert res["success"] is False
    assert "no audio_input spec: server field not yet defined" in res["error"]
    assert res["error_type"] == "invalid_request"
    assert not fake_server.create_calls and not fake_server.create_multipart  # nothing may reach the server on either transport


def test_camera_motion_is_refused_not_dropped(plugin, fake_server):
    """Card refusal (b): camera_motion has no server-side parameter on any
    shortlist model (matrix §3) — explicit refusal, documented cause."""
    p = _conds_provider(plugin, fake_server)
    res = p.generate("orbit", model="MiniMax-H3", camera_motion="orbit")
    assert res["success"] is False
    assert res["error"].startswith("camera_motion: no server-side parameter to wire")
    assert res["error_type"] == "invalid_request"
    assert not fake_server.create_calls and not fake_server.create_multipart  # nothing may reach the server on either transport


def test_advertised_single_image_still_routes(plugin, fake_server):
    """MiniMax-H3 with ONE reference image: count gate (1<=2) and mapping
    (first-frame slot) both clear — the happy single-image path is untouched."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("animate", model="MiniMax-H3",
                     reference_image_urls=["https://example.org/a.png"])
    assert res["success"] is True, res
    assert last_form_body(fake_server)["reference_url"] == "https://example.org/a.png"


def test_image_url_and_reference_list_are_refused_not_dropped(plugin, fake_server):
    """The old code preferred image_url and silently discarded the list.
    Two images ride different doors now — refuse the combination instead."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("animate", model="MiniMax-H3",
                     image_url="https://example.org/first.png",
                     reference_image_urls=["https://example.org/a.png"])
    assert res["success"] is False and res["error_type"] == "invalid_request"
    assert not fake_server.create_calls and not fake_server.create_multipart  # nothing may reach the server on either transport


def test_reference_list_malformed_shape_is_invalid_request(plugin, fake_server):
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("animate", model="MiniMax-H3", reference_video_urls="https://x/clip.mp4")
    assert res["success"] is False and res["error_type"] == "invalid_request"
    assert "list" in res["error"]


def test_malformed_data_url_is_invalid_request(plugin):
    set_key(HSCC_PROXY_API_KEY=KEY)  # key present so we reach reference handling
    p = plugin.OpenAICompatVideoGenProvider()
    res = p.generate("animate", model="m", image_url="data:image/png;base64,!!!notbase64!!!")
    assert res["success"] is False
    assert res["error_type"] == "invalid_request"


# ── video_input / v2v route (t_53172652) ─────────────────────────────────────
# Contract: docs/design/video-input-capability-spec.md. Fake-server leg
# (operator ruling: no live media units). Wire rows pinned per §3:
# http(s) -> JSON video_url; data:/path -> multipart video_reference;
# task_type V2V EXPLICIT on every clip request; source_request_id NEVER sent.

def _v2v_provider(plugin, fake_server, model="MiniMax-H3"):
    set_key(HSCC_PROXY_API_KEY=KEY)
    set_cfg(model=model)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    return p


def test_video_input_table_pinned_to_contract(plugin):
    """§1.3's declared entry + §2's video task enum, verbatim — now folded
    into the ONE _MODEL_CAPS family table (media-combine: one table, not
    two). aspect_ratio's ABSENCE from params is the §1.3 companion rule (a
    params entry without an aspect_ratios list ships an advertised-and-
    refused control; no tier x ratio row is documented). No duration caps:
    ruling Q5. The enum is exactly the video-side members of the image the
    recipes pin (v0.5.22 task_type.py:23-36) — S2V/FL2VA are NOT members
    there, so the client set never spells them."""
    assert plugin._MODEL_CAPS["minimaxh3"]["video_input"] == {
        "params": ["duration", "resolution", "negative_prompt", "seed"],
        "resolutions": ["768p"],
        "note": "edit/restyle a source clip",
        "task_types": ["V2V"],
    }
    assert plugin._VIDEO_TASK_TYPES == {"T2V", "I2V", "TI2V", "V2V", "F2V"}


def test_capabilities_advertise_video_input_as_flat_dict(plugin):
    """Core gates the video_url/source_request_id params on
    isinstance(caps.get("video_input"), dict) — flat, never nested."""
    caps = _v2v_provider(plugin, None).capabilities()
    spec = caps["video_input"]
    assert isinstance(spec, dict)
    assert spec["task_types"] == ["V2V"]
    assert "min_duration" not in spec and "max_duration" not in spec


def test_capabilities_no_video_input_without_entry(plugin):
    p = plugin.OpenAICompatVideoGenProvider()  # configured default: Wan2.2
    assert "video_input" not in p.capabilities()
    assert "video_input" not in p.model_capabilities("Wan2.2-T2V-A14B")


def test_config_video_input_adds_or_replaces_whole_spec(plugin):
    """`models.<id>.video_input` may ADD a door to a presetless model or
    REPLACE the shipped entry — dict-valued entries are never field-merged
    (§1.2), and §4's unblocking path (a served model starts listing F2V via
    task_types) is pure config."""
    spec = {"params": ["duration"], "resolutions": ["720p"], "task_types": ["V2V"]}
    set_cfg(model="Wan2.2-T2V-A14B", openai_compat={"models": {
        "Wan2.2-T2V-A14B": {"video_input": spec},
        "MiniMax-H3": {"video_input": {"task_types": ["V2V"]}}}})
    p = plugin.OpenAICompatVideoGenProvider()
    assert p._resolve_video_input("Wan2.2-T2V-A14B") == spec
    assert p._resolve_video_input("MiniMax-H3") == {"task_types": ["V2V"]}  # replaces, not unions
    assert p._resolve_video_input("NopeModel") is None


def test_http_clip_routes_json_video_url_with_explicit_v2v(plugin, fake_server):
    p = _v2v_provider(plugin, fake_server)
    res = p.generate("restyle neon", model="MiniMax-H3", duration=6,
                     resolution="768p",  # the only tier the spec entry allows
                     video_url="https://example.org/clip.mp4",
                     source_request_id="req-77")
    assert res["success"] is True, res
    assert res["modality"] == "video"
    body = last_form_body(fake_server)
    assert body["task_type"] == "V2V"   # explicit — never let the server pick (§2)
    assert body["video_url"] == "https://example.org/clip.mp4"
    assert body["seconds"] == "6"
    assert body["size"] == "1366x768"   # 768p x 16:9 — the pinned tier works
    # Provenance is consumed client-side: NO server field exists for it
    # (§3), so the create body carries neither it nor a node-side video_path.
    assert "source_request_id" not in body
    assert "video_reference" not in body and "video_path" not in body


def test_data_url_clip_uploads_video_reference_part(plugin, fake_server):
    p = _v2v_provider(plugin, fake_server)
    b64 = base64.b64encode(FAKE_MP4).decode()
    res = p.generate("restyle", model="MiniMax-H3",
                     video_url=f"data:video/mp4;base64,{b64}")
    assert res["success"] is True, res
    assert not fake_server.create_calls, "an upload is never the JSON row"
    ctype, raw = fake_server.create_multipart[-1]
    assert "multipart/form-data" in ctype
    assert b'name="video_reference"' in raw and FAKE_MP4 in raw
    # the multipart transport carries task_type as a FORM FIELD (§2)
    assert b'name="task_type"' in raw and b"V2V" in raw
    assert b'name="prompt"' in raw


def test_local_path_clip_uploads_bytes_never_the_path(plugin, fake_server, tmp_path):
    """A Hermes-side path is only meaningful as an upload — video_path would
    mean a path ON the serving node (§3, reserved, never sent)."""
    clip = tmp_path / "in.mp4"
    clip.write_bytes(FAKE_MP4)
    p = _v2v_provider(plugin, fake_server)
    res = p.generate("restyle", model="MiniMax-H3", video_url=str(clip))
    assert res["success"] is True, res
    ctype, raw = fake_server.create_multipart[-1]
    assert b'name="video_reference"' in raw and FAKE_MP4 in raw
    assert str(clip).encode() not in raw


def test_unreadable_clip_refused_never_degrades_to_t2v(plugin, fake_server, tmp_path):
    p = _v2v_provider(plugin, fake_server)
    res = p.generate("restyle", model="MiniMax-H3",
                     video_url=str(tmp_path / "missing.mp4"))
    assert res["success"] is False and res["error_type"] == "invalid_request"
    assert "video input" in res["error"]
    assert not fake_server.create_calls and not fake_server.create_multipart


def test_zero_byte_clip_is_invalid_request(plugin, fake_server, tmp_path):
    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")
    p = _v2v_provider(plugin, fake_server)
    res = p.generate("restyle", model="MiniMax-H3", video_url=str(empty))
    assert res["success"] is False and res["error_type"] == "invalid_request"
    assert not fake_server.create_calls and not fake_server.create_multipart


def test_empty_clip_string_is_invalid_request(plugin, fake_server):
    p = _v2v_provider(plugin, fake_server)
    res = p.generate("restyle", model="MiniMax-H3", video_url="   ")
    assert res["success"] is False and res["error_type"] == "invalid_request"
    assert not fake_server.create_calls and not fake_server.create_multipart


def test_clip_on_model_without_video_input_is_refused(plugin, fake_server):
    """Config can move between schema build and call; the route still refuses
    — there is no declared task_type to take, and inventing one is §3's
    forbidden default."""
    p = _v2v_provider(plugin, fake_server, model="Wan2.2-T2V-A14B")
    res = p.generate("restyle", video_url="https://example.org/clip.mp4")
    assert res["success"] is False and res["error_type"] == "invalid_request"
    assert "video_input" in res["error"]
    assert not fake_server.create_calls and not fake_server.create_multipart


def test_config_injected_task_type_outside_enum_refused(plugin, fake_server):
    """§2: canonical enum spellings only. A config-injected lowercase 'v2v'
    (or any unknown) is refused client-side — never guessed, never shipped
    to earn a server 400."""
    set_cfg(model="MiniMax-H3", openai_compat={"models": {"MiniMax-H3": {
        "video_input": {"task_types": ["v2v"]}}}})
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    set_key(HSCC_PROXY_API_KEY=KEY)
    res = p.generate("restyle", video_url="https://example.org/clip.mp4")
    assert res["success"] is False and res["error_type"] == "invalid_request"
    assert "task_type" in res["error"]
    assert not fake_server.create_calls and not fake_server.create_multipart


def test_two_declared_task_types_are_refused_not_routed(plugin, fake_server):
    """F2V is declared-but-UNROUTED: an entry naming two tasks cannot be
    disambiguated from a video_generate call and is refused — this data
    guard, not an if-branch, is what keeps extend unreachable (§2)."""
    set_cfg(model="MiniMax-H3", openai_compat={"models": {"MiniMax-H3": {
        "video_input": {"task_types": ["V2V", "F2V"]}}}})
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    set_key(HSCC_PROXY_API_KEY=KEY)
    res = p.generate("extend", video_url="https://example.org/clip.mp4")
    assert res["success"] is False and res["error_type"] == "invalid_request"
    assert not fake_server.create_calls and not fake_server.create_multipart


def test_clip_wire_fields_pure_mapping(plugin, tmp_path):
    """The §3 table as a pure function: url row, data row, path row;
    ValueError/OSError for everything unusable."""
    assert plugin._clip_wire_fields("https://a/b.mp4") == {"video_url": "https://a/b.mp4"}
    assert plugin._clip_wire_fields("http://a/b.mp4") == {"video_url": "http://a/b.mp4"}
    ok = "data:video/mp4;base64," + base64.b64encode(b"xy").decode()
    assert plugin._clip_wire_fields(ok) == {"video_reference": b"xy"}
    clip = tmp_path / "c.mp4"
    clip.write_bytes(b"zz")
    assert plugin._clip_wire_fields(str(clip)) == {"video_reference": b"zz"}
    with pytest.raises(ValueError):
        plugin._clip_wire_fields("data:video/mp4;base64,!!!")
    with pytest.raises(ValueError):
        plugin._clip_wire_fields("data:video/mp4;base64," + base64.b64encode(b"").decode())
    with pytest.raises(OSError):
        plugin._clip_wire_fields("/no-such-dir-xyz/clip.mp4")


def test_clip_task_type_guards_are_closed(plugin):
    assert plugin._clip_task_type({"task_types": ["V2V"]}) == "V2V"
    for bad in ([], "V2V", ["V2V", "F2V"], ["v2v"], ["V2X"], ["F2V", "T2V"], [7]):
        with pytest.raises(ValueError):
            plugin._clip_task_type({"task_types": bad})
    with pytest.raises(ValueError):  # absent key
        plugin._clip_task_type({})


# ── v2v route: the t_aaa13098 arms (card MEDIA-09b test scope) ──────────────
# The route's trigger is the CLIP value itself, not source_request_id (spec
# §3 supersession, parent t_53172652) — so the card's "no source_request_id =>
# no v2v" arm reads as "no clip => normal generate", and provenance must be
# client-side on EVERY row, clip or not.

def test_no_clip_generates_normally_task_type_never_appears(plugin, fake_server):
    """Missing source_request_id (and no clip): NORMAL generate — no
    task_type on the wire, both transports. The card's 'falls through to
    normal generate' arm; the clip-row inverse (task_type V2V WITHOUT any
    source_request_id) is already pinned by the parent block."""
    p = _v2v_provider(plugin, fake_server)
    res = p.generate("a cat", duration=4, resolution="768p")
    assert res["success"] is True, res
    assert res["modality"] == "text"
    body = last_form_body(fake_server)  # a file part here would RAISE — the
    assert "task_type" not in body     # upload row is a different body
    assert "video_url" not in body and "video_reference" not in body
    assert not fake_server.create_calls  # a faithful create() never posts JSON
    # Provenance stays client-side on the NON-clip row too (spec §3: no
    # server field exists — the only difference from the clip row is the
    # route, never the leak).
    res = p.generate("a cat", source_request_id="req-1")
    assert res["success"] is True, res
    body2 = last_form_body(fake_server)
    assert "source_request_id" not in body2
    assert "task_type" not in body2


def test_absent_or_null_clip_does_not_route(plugin, fake_server):
    """'Both video_url and video_reference absent' is the non-route shape:
    absent, explicit None or an omitted clip kwarg never opens the clip door
    (a null clip is an ordinary generate, NOT a clip-validation error). The
    provider-side empty-string refusal is pinned next door by
    test_empty_clip_string_is_invalid_request; the server-side clip-less +
    task_type-less request is simply an ordinary T2V/I2V job."""
    p = _v2v_provider(plugin, fake_server)
    for kwargs in ({}, {"video_url": None}):
        res = p.generate("a cat", **kwargs)
        assert res["success"] is True, (kwargs, res)
    for body in fake_server.create_calls:
        assert "task_type" not in body
        assert "video_url" not in body


def test_server_side_task_type_rejection_is_the_servers_word(plugin, fake_server):
    """Unsupported task_type, server-lens arm: a value that clears the client
    enum guard can still be unsupported by the served variant/model — the
    400 belongs to the SERVER and the provider forwards it verbatim
    (api_error), never rewrites task_type, retries a corrected guess, or
    silently downgrades the job to a task_type-less create (ruling Q5
    posture: the server is the model-support authority). Client-lens
    rejection (lowercase 'v2v' never shipped) is
    test_config_injected_task_type_outside_enum_refused."""
    p = _v2v_provider(plugin, fake_server)
    fake_server.mode = "create400"
    fake_server.create400_message = "task_type V2V is not supported by this model variant"
    res = p.generate("restyle", video_url="https://example.org/clip.mp4")
    assert res["success"] is False and res["error_type"] == "api_error"
    assert "task_type V2V is not supported" in res["error"]
    # the 400 was refused before recording, so no create was ever accepted —
    # no task_type-less fallback job quietly completed
    assert not fake_server.create_calls and not fake_server.create_multipart


def test_f2v_ships_unrouted_config_is_the_only_door(plugin, fake_server):
    """f2v path: NOT implemented by any shipped code path. F2V is a declared
    server enum VALUE (docs/design/video-input-capability-spec.md §2;
    tracking doc for the 09-series cards:
    docs/design/media-serving-support-matrix.md), and per §4 the only
    unblocking path is an operator config entry: the route forwards whatever
    a SINGLE-valued entry declares, so the shipped MiniMax-H3 preset
    (task_types ["V2V"]) can only ever emit V2V — no branch, constant or
    default in the provider ever spells F2V onto the wire. An explicit
    F2V-only entry flips it: config, verified on the wire."""
    assert "F2V" in plugin._VIDEO_TASK_TYPES
    for caps in plugin._MODEL_CAPS.values():
        assert "F2V" not in caps.get("video_input", {}).get("task_types", [])
    # Shipped preset: a clip request emits V2V regardless of caller intent.
    p = _v2v_provider(plugin, fake_server)
    res = p.generate("extend", video_url="https://example.org/clip.mp4")
    assert res["success"] is True, res
    assert last_form_body(fake_server)["task_type"] == "V2V"
    # An operator who DOCUMENTS an f2v variant declares it; the route then
    # forwards exactly that (§4) — still never a client-side guess.
    set_cfg(model="MiniMax-H3", openai_compat={"models": {"MiniMax-H3": {
        "video_input": {"task_types": ["F2V"]}}}})
    p2 = plugin.OpenAICompatVideoGenProvider()
    p2._base_url = lambda: fake_server.base_url
    p2._poll_interval = lambda: 0.05
    set_key(HSCC_PROXY_API_KEY=KEY)
    res = p2.generate("extend", video_url="https://example.org/clip.mp4")
    assert res["success"] is True, res
    assert last_form_body(fake_server)["task_type"] == "F2V"


# ── plugin registration contract ─────────────────────────────────────────────

class _Ctx:
    def __init__(self):
        self.registered = []

    def register_video_gen_provider(self, provider):
        self.registered.append(provider)


def test_register_wires_instance_into_registry(plugin):
    ctx = _Ctx()
    plugin.register(ctx)
    assert len(ctx.registered) == 1
    assert ctx.registered[0].name == "openai_compat"


# ── per-model capabilities (t_cad5684e, MEDIA-09d surface) ───────────────────
#
# Core gate being pinned here: tools/video_generation_tool.py _CAPABILITY_PARAMS
# advertises the `audio` / `upscale` tool args ONLY when capabilities() carries
# supports_audio / supports_upscale True — so asserting those keys per model IS
# asserting the tool schema routes the arg for that model.

def test_audio_capable_models_advertise_audio(plugin):
    """LTX-2.5 and MiniMax-H3 mux native audio into the MP4 by default
    (media-serving-support-matrix.md addendum §2) — the `audio` tool arg must
    be routable for every id spelling of them."""
    p = plugin.OpenAICompatVideoGenProvider()
    for model in ("LTX-2.5", "LTX-2.5-Diffusers", "ltx2.5-prod",
                  "MiniMax-H3", "minimax-h3-ref2va", "minimax_h3_t2va"):
        caps = p.model_capabilities(model)
        assert caps["supports_audio"] is True, model
        assert caps["supports_upscale"] is True, model


def test_wan22_stays_silent_but_upscalable(plugin):
    """Wan2.2 has no audio row (addendum §2): supports_audio stays False.
    supports_upscale is True because enable_upscaling is a GENERAL /v1/videos
    input field (addendum §1), not a model-specific declared extension."""
    p = plugin.OpenAICompatVideoGenProvider()
    caps = p.model_capabilities("Wan2.2-T2V-A14B")
    assert caps["supports_audio"] is False
    assert caps["supports_upscale"] is True


def test_unknown_model_gets_base_surface(plugin):
    """Nothing we cannot point a server-doc row at is advertised — an unknown
    model (and Wan-Animate-2, a DIFFERENT §2 family row) gets base caps."""
    p = plugin.OpenAICompatVideoGenProvider()
    for model in ("Mystery-Model-9", "Wan-Animate-2"):
        caps = p.model_capabilities(model)
        assert caps["supports_audio"] is False, model
        assert caps["supports_upscale"] is False, model
        assert caps["supports_seed"] is True, model          # base still applies


def test_capabilities_follow_configured_model(plugin):
    """capabilities() takes no model argument (core's dynamic schema calls it
    bare) — it resolves the configured model, same precedence generate() uses."""
    set_cfg(model="LTX-2.5")
    caps = plugin.OpenAICompatVideoGenProvider().capabilities()
    assert caps["supports_audio"] is True


def test_capabilities_default_to_first_tier_model(plugin):
    """No config at all => DEFAULT_MODEL (Wan2.2) row: silent."""
    caps = plugin.OpenAICompatVideoGenProvider().capabilities()
    assert caps["supports_audio"] is False
    assert caps["supports_upscale"] is True


def test_config_per_model_capabilities_override(plugin):
    """Operator escape hatch: video_gen.openai_compat.models.<id>.capabilities
    wins over the shipped family table — and a config key may be a family
    prefix covering a served alias."""
    set_cfg(openai_compat={
        "model": "ltx2.5-prod",
        "models": {"ltx2.5": {"capabilities": {"supports_audio": False}}},
    })
    p = plugin.OpenAICompatVideoGenProvider()
    caps = p.capabilities()
    assert caps["supports_audio"] is False       # override flipped the family default
    assert caps["supports_upscale"] is True      # untouched keys keep family value


def test_capabilities_dicts_are_independent(plugin):
    """Core mutates the caps dict it gets; a second call must not inherit it."""
    p = plugin.OpenAICompatVideoGenProvider()
    c1 = p.capabilities()
    c1["aspect_ratios"].append("99:99")
    c1["supports_audio"] = True
    c2 = p.capabilities()
    assert "99:99" not in c2["aspect_ratios"]
    assert c2["supports_audio"] is False


# ── supports_fl2va: the per-model data row for MEDIA-09a (t_e1730d06) ────────
#
# FLF2V (first+last frame -> video) is a per-server-model fact, not a
# provider-wide one: media-serving-support-matrix.md §4 — MiniMax-H3 serves it
# ("fl2va" task, first/last/both keyframes), Wan2.2 has "no FLF2V", LTX-2.5 is
# ✗ server-side. This card lands ONLY the declaration; the end_image_url ->
# task_type=fl2va request mapping is the child card (t_048064f7).

def test_minimax_h3_declares_fl2va(plugin):
    """The one family with a matrix ✅ FLF2V row (server task 'fl2va')."""
    p = plugin.OpenAICompatVideoGenProvider()
    for model in ("MiniMax-H3", "minimax-h3-fl2va", "minimax_h3_prod"):
        assert p.model_capabilities(model)["supports_fl2va"] is True, model


def test_other_families_and_unknown_default_to_no_fl2va(plugin):
    """The safe default: Wan2.2 / LTX-2.5 / any unknown id report NO fl2va.

    LTX-2.5's FLF2V is upstream-only (✗ server-side, matrix §2 row) — being
    audio-capable must NOT drag fl2va along with it.
    """
    p = plugin.OpenAICompatVideoGenProvider()
    for model in ("Wan2.2-T2V-A14B", "LTX-2.5", "Mystery-Model-9"):
        caps = p.model_capabilities(model)
        assert caps["supports_fl2va"] is False, model


def test_fl2va_follows_configured_model(plugin):
    """capabilities() (bare, schema-build path) answers for the configured model."""
    set_cfg(model="MiniMax-H3")
    assert plugin.OpenAICompatVideoGenProvider().capabilities()["supports_fl2va"] is True
    set_cfg(model="Wan2.2-T2V-A14B")
    assert plugin.OpenAICompatVideoGenProvider().capabilities()["supports_fl2va"] is False


def test_fl2va_mirrors_supports_end_image_for_the_tool_surface(plugin):
    """Core's video_generate tool gates ``end_image_url`` on the capability key
    ``supports_end_image`` (tools/video_generation_tool.py), so the provider
    must mirror it from the source of truth it actually honours —
    ``supports_fl2va``. Non-fl2va models expose neither."""
    p = plugin.OpenAICompatVideoGenProvider()
    assert p.model_capabilities("MiniMax-H3")["supports_end_image"] is True
    assert p.capabilities()["supports_end_image"] is False  # default model is Wan2.2


def test_fl2va_config_override_both_directions(plugin):
    """Operator override can deny (licence/rollout) or grant (future served model).

    The licence row matters here: MiniMax H3 grant excludes EU/UK/KR/US — an
    operator off-limits can flip the shipped True to False via
    video_gen.openai_compat.models.<id>.capabilities.supports_fl2va.
    """
    set_cfg(openai_compat={
        "model": "minimax-h3-eu-edge",
        "models": {"minimax-h3-eu-edge": {"capabilities": {"supports_fl2va": False}}},
    })
    assert plugin.OpenAICompatVideoGenProvider().capabilities()["supports_fl2va"] is False
    set_cfg(openai_compat={
        "model": "some-new-model",
        "models": {"some-new-model": {"capabilities": {"supports_fl2va": True}}},
    })
    assert plugin.OpenAICompatVideoGenProvider().capabilities()["supports_fl2va"] is True


# ── fl2va request mapping: end_image_url -> task_type + last_frame_url ───────
# (t_048064f7 / MEDIA-09a). The Hermes tool hands the provider an
# ``end_image_url`` kwarg (already confined/inlined); a fl2va-capable model
# turns it into ``task_type=fl2va`` + ``last_frame_url``, both through
# extra_body — openai SDK videos.create() takes no other extension fields
# (top-level reference_url is a TypeError on 2.54.0; proven by the e2e leg).

def test_fl2va_sends_task_type_and_last_frame_url(plugin, fake_server, tmp_path):
    """AC1 (t_56a587d0 update): an UNLOCKED fl2va model + end_image_url =>
    outbound body carries task_type=fl2va and the second-image field, first
    frame untouched. The unlock here is a passing smoke record; the
    table row alone only buys a refusal (pinned just below)."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    fl2va_smoke_record(tmp_path, "MiniMax-H3")
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("cat pans to owl", model="MiniMax-H3",
                     image_url="https://example.org/first.png",
                     end_image_url="https://example.org/last.png")
    assert res["success"] is True, res.get("error")
    body = last_form_body(fake_server)
    assert body["task_type"] == "fl2va"
    assert body["last_frame_url"] == "https://example.org/last.png"
    assert body["reference_url"] == "https://example.org/first.png"
    assert res["modality"] == "image"


def test_fl2va_needs_a_first_frame(plugin, fake_server):
    """fl2va is first+last: an end frame alone would be a first-frame-less
    keyframe pair — refused, never guessed."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("pan", model="MiniMax-H3",
                     end_image_url="https://example.org/last.png")
    assert res["success"] is False
    assert res["error_type"] == "invalid_request"
    assert "image_url" in res["error"]
    assert not fake_server.create_calls and not fake_server.create_multipart


def test_end_image_url_on_unsupported_model_is_descriptive_error(plugin, fake_server):
    """AC2: non-fl2va model + end_image_url => refusal naming the missing
    capability and the fix (leave it out / pick an fl2va id). No silent drop."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("a cat", model="Wan2.2-T2V-A14B",
                     image_url="https://example.org/first.png",
                     end_image_url="https://example.org/last.png")
    assert res["success"] is False
    assert res["error_type"] == "invalid_request"
    assert "fl2va" in res["error"] and "Wan2.2-T2V-A14B" in res["error"]
    assert not fake_server.create_calls and not fake_server.create_multipart


def test_end_image_url_on_default_model_refuses_without_model_kwarg(plugin, fake_server):
    """t_b3f330b8 arm (b), the DEFAULT leg: a caller who never passes ``model=``
    on the shipped default deployment (empty video_gen config => Wan2.2, ruling:
    default stays first-tier) gets the same descriptive refusal, and it names
    the model it RESOLVED. The request-time check runs against the resolved id,
    not against the family table, so the guard holds on the path real traffic
    takes when an operator leaves the config at its default."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    set_cfg()  # empty config: the resolution chain ends at DEFAULT_MODEL
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("a cat",
                     image_url="https://example.org/first.png",
                     end_image_url="https://example.org/last.png")
    assert res["success"] is False
    assert res["error_type"] == "invalid_request"
    assert res["model"] == "Wan2.2-T2V-A14B"
    assert "fl2va" in res["error"] and "Wan2.2-T2V-A14B" in res["error"]
    assert not fake_server.create_calls and not fake_server.create_multipart


def test_end_image_url_respects_config_deny(plugin, fake_server):
    """A licence denial is effective at request time too: the served id ships
    True via the family row but the operator override says False => refused."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    set_cfg(openai_compat={
        "models": {"minimax-h3-eu-edge": {"capabilities": {"supports_fl2va": False}}},
    })
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("pan", model="minimax-h3-eu-edge",
                     image_url="https://example.org/first.png",
                     end_image_url="https://example.org/last.png")
    assert res["success"] is False
    assert res["error_type"] == "invalid_request"
    assert not fake_server.create_calls and not fake_server.create_multipart


def test_fl2va_data_url_end_frame_is_not_implemented(plugin, fake_server):
    """The SDK ships exactly one file part (input_reference = first frame), so
    a data:/local end frame has no wire form yet — refused with the fix, never
    silently sent as a keyframe pair missing its end."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    png_b64 = base64.b64encode(b"fake-png-bytes").decode()
    res = p.generate("pan", model="MiniMax-H3",
                     image_url="https://example.org/first.png",
                     end_image_url=f"data:image/png;base64,{png_b64}")
    assert res["success"] is False
    assert res["error_type"] == "not_implemented"
    assert "http" in res["error"]
    assert not fake_server.create_calls and not fake_server.create_multipart


def test_fl2va_bytes_first_frame_with_url_end_frame(plugin, fake_server,
                                                    tmp_path):
    """input_reference multipart + extra_body fields ride the same form: a
    data:/local FIRST frame with an http(s) end frame ships working."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    fl2va_smoke_record(tmp_path, "MiniMax-H3")  # unlock (t_56a587d0)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    png_b64 = base64.b64encode(b"fake-png-bytes").decode()
    res = p.generate("pan", model="MiniMax-H3",
                     image_url=f"data:image/png;base64,{png_b64}",
                     end_image_url="https://example.org/last.png")
    assert res["success"] is True, res.get("error")
    ctype, raw = fake_server.create_multipart[-1]
    assert b"fake-png-bytes" in raw and b"last_frame_url" in raw and b"fl2va" in raw


def test_no_end_image_url_request_unchanged(plugin, fake_server):
    """AC3 (regression guard): a call without end_image_url on the SAME model
    sends no task_type and no second-frame field at all."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("a cat", model="MiniMax-H3",
                     image_url="https://example.org/first.png")
    assert res["success"] is True, res.get("error")
    body = last_form_body(fake_server)
    assert "task_type" not in body and "last_frame_url" not in body
    assert body["reference_url"] == "https://example.org/first.png"


# ── fl2va proof gate: believed (table) vs proven (t_56a587d0) ────────────────
# An unproven feature is refused at the moment of USE, never at install —
# the closed PR 1140 gated bootstrap and the release check for everybody
# over exactly this wire guess. The unlock is either an explicit operator
# grant (an act needs no proof appended) or a passing GB10 smoke record at
# ~/.hscc/video_gen_fl2va_smoke.json (the plugin-fixture fake home).

def _fl2va_request(plugin, fake_server, model="MiniMax-H3"):
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    return p.generate("cat pans to owl", model=model,
                      image_url="https://example.org/first.png",
                      end_image_url="https://example.org/last.png")


def test_fl2va_table_grant_alone_is_refused_at_use(plugin, fake_server):
    """Belief ships, proof must be earned: the shipped table row alone does
    NOT put an fl2va pair on the wire. The refusal carries all three
    actionable facts — what is unproven, how to run the smoke, how to
    allow it — and NOTHING left this process (no request)."""
    res = _fl2va_request(plugin, fake_server)
    assert res["success"] is False
    assert res["error_type"] == "not_implemented"
    err = res["error"]
    assert "MiniMax-H3" in err and "NOT PROVEN" in err
    assert "scripts/gb10_fl2va_smoke.py" in err
    assert "video_gen_fl2va_smoke.json" in err
    assert "supports_fl2va: true" in err
    assert not fake_server.create_calls and not fake_server.create_multipart


def test_fl2va_explicit_config_grant_unlocks(plugin, fake_server):
    """The operator grant is the fast path: config setting the capability
    IS the decision, no record needed (the licence-denial path above stays
    effective because an explicit False refuses upstream of this gate)."""
    set_cfg(openai_compat={
        "models": {"MiniMax-H3": {"capabilities": {"supports_fl2va": True}}},
    })
    res = _fl2va_request(plugin, fake_server)
    assert res["success"] is True, res.get("error")
    assert last_form_body(fake_server)["task_type"] == "fl2va"


def test_fl2va_passing_smoke_record_unlocks(plugin, fake_server, tmp_path):
    """A passing record for the model is the proven path — request goes out."""
    fl2va_smoke_record(tmp_path, "MiniMax-H3", status="pass")
    res = _fl2va_request(plugin, fake_server)
    assert res["success"] is True, res.get("error")
    assert last_form_body(fake_server)["task_type"] == "fl2va"


def test_fl2va_failed_or_other_model_record_does_not_unlock(plugin, fake_server,
                                                            tmp_path):
    fl2va_smoke_record(tmp_path, "MiniMax-H3", status="fail")
    res = _fl2va_request(plugin, fake_server)
    assert res["success"] is False and "NOT PROVEN" in res["error"]
    fl2va_smoke_record(tmp_path, "Wan2.2-T2V-A14B", status="pass")
    res = _fl2va_request(plugin, fake_server)  # a pass for ANOTHER model
    assert res["success"] is False and "NOT PROVEN" in res["error"]
    assert not fake_server.create_calls and not fake_server.create_multipart


def test_fl2va_unlock_matches_normalized_alias(plugin, fake_server, tmp_path):
    """The record names ONE model but served aliases of it are the same
    model to every other gate in this plugin — the unlock matches through
    the SAME normalization the capability table keys on."""
    fl2va_smoke_record(tmp_path, "minimax_h3_edge", status="pass")
    res = _fl2va_request(plugin, fake_server, model="MiniMax-H3-EDGE")
    assert res["success"] is True, res.get("error")
    assert last_form_body(fake_server)["task_type"] == "fl2va"


def test_fl2va_corrupt_record_file_fails_closed(plugin, fake_server, tmp_path):
    """An unreadable store is not a pass (fail-closed at use, one refused
    call) — but it is also never an exception path out of generate()."""
    (tmp_path / "fake-home" / ".hscc" / "video_gen_fl2va_smoke.json").write_text(
        "{not json", encoding="utf-8")
    res = _fl2va_request(plugin, fake_server)
    assert res["success"] is False and "NOT PROVEN" in res["error"]
    assert not fake_server.create_calls and not fake_server.create_multipart


def test_fl2va_proof_gate_touches_no_install_surface(plugin):
    """The card law in code form: the gate reads ONE file under HOME and
    nothing else — no HSCC_DIR, no configs/, no exit-4 vocabulary."""
    import inspect
    src = inspect.getsource(plugin)
    for banned in ("install_payload", "release_check", "exit 4", "HSCC_DIR",
                   "configs/video_gen"):
        assert banned not in src, banned


# ── combination law: last frame + clip, references + clip (media-combine) ────
# One decision point on the product side (``_task_type_for``), pinned here.
# Every other route-level test asserts one arm; these two assert how the
# A-lane (fl2va) and B-lane (V2V) features interact IN ONE REQUEST.


def test_last_frame_plus_clip_is_refused_in_one_place(plugin, fake_server):
    """end_image_url + video_url in ONE request: REFUSED with a clear
    message before anything is read or submitted. The clip route takes its
    task_type from the declared video_input entry and no declared task
    consumes an end frame — so the combination dies at the single
    task_type decision, never as two features overwriting each other's
    field on the wire."""
    p = _v2v_provider(plugin, fake_server)
    res = p.generate("restyle neon", model="MiniMax-H3",
                     image_url="https://example.org/first.png",
                     end_image_url="https://example.org/last.png",
                     video_url="https://example.org/clip.mp4")
    assert res["success"] is False and res["error_type"] == "invalid_request", res
    assert "cannot be combined" in res["error"] and "V2V" in res["error"]
    assert not fake_server.create_calls and not fake_server.create_multipart


def test_references_plus_clip_is_one_v2v_request(plugin, fake_server):
    """reference_image_urls + video_url in ONE request: SUPPORTED —
    ref2va's documented shape (image + video references with a V2V task,
    support-matrix addendum §2). First reference lands as
    ``reference_url``, the clip as ``video_url``, one explicit
    ``task_type=V2V`` — all three in a single submitted body."""
    p = _v2v_provider(plugin, fake_server)
    res = p.generate("restyle neon", model="MiniMax-H3", resolution="768p",
                     reference_image_urls=["https://example.org/style.png"],
                     video_url="https://example.org/clip.mp4")
    assert res["success"] is True, res.get("error")
    body = last_form_body(fake_server)
    assert body["task_type"] == "V2V"
    assert body["video_url"] == "https://example.org/clip.mp4"
    assert body["reference_url"] == "https://example.org/style.png"


# ── server tunables passthrough (t_5eac6299, MEDIA-09d) ─────────────────────
# Opt-in GENERAL /v1/videos fields (support-matrix §1): fps, num_frames,
# x264_preset, output_quality, enable_upscaling(+_model_path/_scale). Tool
# args ride model_options (plus core's named upscale bool), config defaults
# ride video_gen.openai_compat.tunables; an absent field ships NO key and no
# value is ever clamped (ruling Q5 — the server owns validation).


def _tun(p, fake_server):
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    return p


def test_model_options_advertised_general_always_upscale_per_gate(plugin):
    """Schema-side half of the gate: the four GENERAL tunables are advertised
    for every model of this server family; the two upscale companions appear
    only where capabilities() grants supports_upscale. Configured model here
    is Wan2.2 — a §2 shortlist family, so the companions ride."""
    p = plugin.OpenAICompatVideoGenProvider()
    surface = p.capabilities()["model_options"]
    assert {"fps", "num_frames", "x264_preset", "output_quality"} <= set(surface)
    assert {"enable_upscaling_model_path", "enable_upscaling_scale"} <= set(surface)


def test_model_options_upscale_companions_absent_without_gate(plugin):
    """An unknown family (base surface, supports_upscale False) advertises the
    GENERAL tunables only — core's name check then refuses the upscale
    companions per model, no second table anywhere."""
    p = plugin.OpenAICompatVideoGenProvider()
    p._resolved_model = lambda: "Mystery-V1"
    surface = p.capabilities()["model_options"]
    assert {"fps", "num_frames", "x264_preset", "output_quality"} <= set(surface)
    assert "enable_upscaling_model_path" not in surface
    assert "enable_upscaling_scale" not in surface


def test_model_options_descriptions_mark_advanced_optionals(plugin):
    """AC: the tool schema shows these as optional advanced params, not
    required knobs and not with client-side ranges."""
    p = plugin.OpenAICompatVideoGenProvider()
    for key, param in p.capabilities()["model_options"].items():
        assert "Advanced" in param["description"], key
        assert "minimum" not in param and "maximum" not in param and "enum" not in param, key


def test_tunables_model_options_flow_verbatim(plugin, fake_server):
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = _tun(plugin.OpenAICompatVideoGenProvider(), fake_server)
    res = p.generate("a cat", model="Wan2.2-T2V-A14B",
                     model_options={"fps": 30.5, "num_frames": 121,
                                    "x264_preset": "slow", "output_quality": 21})
    assert res["success"] is True, res.get("error")
    body = last_form_body(fake_server)
    assert body["fps"] == "30.5" and body["num_frames"] == "121"
    assert body["x264_preset"] == "slow" and body["output_quality"] == "21"


def test_tunables_absent_fields_ship_no_key(plugin, fake_server):
    """AC opt-in law: a request with NO tunables carries none of the seven
    fields — the server default stays authoritative (ruling Q5)."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = _tun(plugin.OpenAICompatVideoGenProvider(), fake_server)
    res = p.generate("a cat", model="Wan2.2-T2V-A14B",
                     model_options={"fps": 30})
    assert res["success"] is True, res.get("error")
    body = last_form_body(fake_server)
    assert body["fps"] == "30"
    for field in ("num_frames", "x264_preset", "output_quality", "enable_upscaling",
                  "upscaling_model_path", "upscaling_scale"):
        assert field not in body, field


def test_upscale_arg_maps_to_enable_upscaling(plugin, fake_server):
    """The tool-side name is core's (upscale, advertised via
    _CAPABILITY_PARAMS/supports_upscale); the wire name is the server's."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = _tun(plugin.OpenAICompatVideoGenProvider(), fake_server)
    res = p.generate("a cat", model="LTX-2.5", upscale=True)
    assert res["success"] is True, res.get("error")
    assert last_form_body(fake_server)["enable_upscaling"] == "true"


def test_upscale_false_is_still_explicit(plugin, fake_server):
    """False is a VALUE, not an absence: a caller that says don't-upscale
    says so on the wire (an omitted key would leave the server default
    in charge, which is a different request)."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = _tun(plugin.OpenAICompatVideoGenProvider(), fake_server)
    res = p.generate("a cat", model="Wan2.2-T2V-A14B", upscale=False)
    assert res["success"] is True, res.get("error")
    assert last_form_body(fake_server)["enable_upscaling"] == "false"


def test_config_tunables_fill_absent_and_model_options_wins_per_field(plugin, fake_server):
    set_key(HSCC_PROXY_API_KEY=KEY)
    set_cfg(openai_compat={"tunables": {"fps": 24, "x264_preset": "medium",
                                        "output_quality": 18}})
    p = _tun(plugin.OpenAICompatVideoGenProvider(), fake_server)
    res = p.generate("a cat", model="Wan2.2-T2V-A14B",
                     model_options={"fps": 30})
    assert res["success"] is True, res.get("error")
    body = last_form_body(fake_server)
    assert body["fps"] == "30"          # tool arg beats config, this field
    assert body["x264_preset"] == "medium" and body["output_quality"] == "18"  # config fills the rest


def test_no_client_caps_absurd_values_pass_verbatim(plugin, fake_server):
    """AC: NO client-side validation caps. Out-of-any-imaginable-range fps, a
    zero frame count, a nonsense preset — none are clamped or refused here;
    the server's 400 is the only verdict (ruling Q5, ops doc
    'The server owns validation')."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = _tun(plugin.OpenAICompatVideoGenProvider(), fake_server)
    res = p.generate("a cat", model="Wan2.2-T2V-A14B",
                     model_options={"fps": 999999.9, "num_frames": 0,
                                    "x264_preset": "banana"})
    assert res["success"] is True, res.get("error")
    body = last_form_body(fake_server)
    assert body["fps"] == "999999.9" and body["num_frames"] == "0"
    assert body["x264_preset"] == "banana"


def test_upscale_companions_flow_with_gate(plugin, fake_server):
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = _tun(plugin.OpenAICompatVideoGenProvider(), fake_server)
    res = p.generate("a cat", model="LTX-2.5",
                     model_options={"enable_upscaling_scale": 2,
                                    "enable_upscaling_model_path": "/srv/real-esrgan.pth"})
    assert res["success"] is True, res.get("error")
    body = last_form_body(fake_server)
    # tool-side key -> WIRE name (the pin spells the companions WITHOUT the
    # enable_ prefix — _SERVER_JSON_FIELDS refuses any other spelling)
    assert body["upscaling_scale"] == "2"
    assert body["upscaling_model_path"] == "/srv/real-esrgan.pth"


def test_tool_requested_upscale_on_ungated_model_refuses(plugin, fake_server):
    """Never silently drop an explicit caller input: an upscale-group field
    handed by the tool to a model without supports_upscale is REFUSED before
    submission, naming the capability and the operator lever."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = _tun(plugin.OpenAICompatVideoGenProvider(), fake_server)
    res = p.generate("a cat", model="Mystery-V1", upscale=True)
    assert res["success"] is False and res["error_type"] == "invalid_request", res
    assert "supports_upscale" in res["error"]
    assert not fake_server.create_calls and not fake_server.create_multipart


def test_config_upscale_on_ungated_model_is_omitted_not_fatal(plugin, fake_server):
    """An ambient fleet default must not fail every generation on a model
    that does not upscale: config-only, no gate => the key is left out
    (debug-logged), the job still ships."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    set_cfg(openai_compat={"tunables": {"enable_upscaling": True, "fps": 24}})
    p = _tun(plugin.OpenAICompatVideoGenProvider(), fake_server)
    res = p.generate("a cat", model="Mystery-V1")
    assert res["success"] is True, res.get("error")
    body = last_form_body(fake_server)
    assert "enable_upscaling" not in body
    assert body["fps"] == "24"


def test_config_upscale_on_gated_model_ships(plugin, fake_server):
    set_key(HSCC_PROXY_API_KEY=KEY)
    set_cfg(openai_compat={"tunables": {"enable_upscaling": True}})
    p = _tun(plugin.OpenAICompatVideoGenProvider(), fake_server)
    res = p.generate("a cat", model="MiniMax-H3")
    assert res["success"] is True, res.get("error")
    assert last_form_body(fake_server)["enable_upscaling"] == "true"


def test_config_operator_grant_moves_the_request_gate(plugin, fake_server):
    """One table law: the request-side gate reads the SAME
    models.<id>.capabilities surface as the schema — a denied LTX alias
    refuses the tool's upscale arg at request time too."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    set_cfg(openai_compat={
        "models": {"ltx2.5-edge": {"capabilities": {"supports_upscale": False}}}})
    p = _tun(plugin.OpenAICompatVideoGenProvider(), fake_server)
    res = p.generate("a cat", model="ltx2.5-edge", upscale=True)
    assert res["success"] is False and res["error_type"] == "invalid_request", res
    assert not fake_server.create_calls and not fake_server.create_multipart


def test_default_request_ships_none_of_the_seven_tunable_keys(plugin, fake_server):
    """AC (b), complete form: a plain generate() — no model_options, no
    config tunables, no upscale arg — carries NONE of the seven fields,
    including fps (the omission test above ships fps=30 as its anchor, so
    fps-absent was pinned only for the other six). Every server default
    stays authoritative (ruling Q5)."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = _tun(plugin.OpenAICompatVideoGenProvider(), fake_server)
    res = p.generate("a cat", model="Wan2.2-T2V-A14B")
    assert res["success"] is True, res.get("error")
    body = last_form_body(fake_server)
    for field in ("fps", "num_frames", "x264_preset", "output_quality",
                  "enable_upscaling", "upscaling_model_path", "upscaling_scale"):
        assert field not in body, field


def test_config_upscale_companions_ship_on_gated_model(plugin, fake_server):
    """AC (a) config route for the two companions: config keys keep the card
    names (tunables.enable_upscaling_model_path/_scale) and land on the wire
    under the pin's spelling (upscaling_model_path/_scale, no enable_
    prefix). The bool is NOT required — each field resolves independently."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    set_cfg(openai_compat={"tunables": {
        "enable_upscaling_model_path": "/srv/realesrgan.pth",
        "enable_upscaling_scale": 2}})
    p = _tun(plugin.OpenAICompatVideoGenProvider(), fake_server)
    res = p.generate("a cat", model="LTX-2.5")
    assert res["success"] is True, res.get("error")
    body = last_form_body(fake_server)
    assert body["upscaling_model_path"] == "/srv/realesrgan.pth"
    assert body["upscaling_scale"] == "2"
    assert "enable_upscaling" not in body   # config set no bool: no key


def test_config_upscale_companions_on_ungated_model_are_omitted(plugin, fake_server):
    """AC gate, config-only companions: same leave-out-not-fail law as the
    bool (test_config_upscale_on_ungated_model_is_omitted_not_fatal), proven
    per-key for the two companions on an ungated family."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    set_cfg(openai_compat={"tunables": {
        "enable_upscaling_model_path": "/srv/realesrgan.pth",
        "enable_upscaling_scale": 2,
        "num_frames": 81}})
    p = _tun(plugin.OpenAICompatVideoGenProvider(), fake_server)
    res = p.generate("a cat", model="Mystery-V1")
    assert res["success"] is True, res.get("error")
    body = last_form_body(fake_server)
    assert "upscaling_model_path" not in body
    assert "upscaling_scale" not in body
    assert body["num_frames"] == "81"   # GENERAL tunables keep flowing

# ── MEDIA-09c gap arms (t_11753ae4) ─────────────────────────────────────────
# The parent card pinned the max 2/1/1 envelope, the image-side count gate
# and the hybrid keyframe. These close the remaining rows of the same table:
# each SINGLE non-image kind routing on its own, the per-kind count gates the
# card asked for ("exceeding max_reference_*" is plural), and a negative
# control for the harness gate itself. Card law throughout: anything the
# model does not advertise dies before the wire.

def test_ref2va_video_only_refs_take_the_conditions_route(plugin, fake_server):
    """reference_video_urls ALONE crosses into the conditions route —
    _needs_conditions_route fires on any video ref, there is no legacy
    video slot. The first-frame slot stays empty and the generic clip
    video_url field (a different door) is never written."""
    p = _conds_provider(plugin, fake_server)
    res = p.generate("restyle", model="MiniMax-H3",
                     reference_video_urls=["https://example.org/clip.mp4"])
    assert res["success"] is True, res.get("error")
    body = fake_server.create_calls[-1]
    assert body["task"] == "ref2va"
    assert body["conditions"] == [
        {"type": "video", "uri": "https://example.org/clip.mp4", "role": "reference"}]
    assert "reference_url" not in body and "video_url" not in body


def test_ref2va_audio_only_ref_takes_the_conditions_route(plugin, fake_server):
    """An audio reference alone (no image, no end frame): audio has no
    legacy slot at all, so the route must fire and the entry must be typed
    `audio` with role `reference` and NO frame_index."""
    p = _conds_provider(plugin, fake_server)
    res = p.generate("speak", model="MiniMax-H3",
                     reference_audio_urls=["https://example.org/voice.wav"])
    assert res["success"] is True, res.get("error")
    body = fake_server.create_calls[-1]
    assert body["task"] == "ref2va"
    assert body["conditions"] == [
        {"type": "audio", "uri": "https://example.org/voice.wav", "role": "reference"}]
    assert "audio_url" not in body, "the refused avatar field never rides along"


def test_ref2va_video_refs_beyond_advertised_max_are_refused(plugin, fake_server):
    """max_reference_videos=1: a 2nd video ref dies at the count gate
    naming the arg and the cap. The addendum documents no wider video
    envelope, so nothing may reach the wire."""
    p = _conds_provider(plugin, fake_server)
    res = p.generate("restyle", model="MiniMax-H3",
                     reference_image_urls=["https://example.org/a.png"],
                     reference_video_urls=["https://example.org/c1.mp4",
                                           "https://example.org/c2.mp4"])
    assert res["success"] is False and res["error_type"] == "invalid_request"
    assert "reference_video_urls" in res["error"] and "at most 1" in res["error"]
    assert not fake_server.create_calls and not fake_server.create_multipart  # nothing may reach the server on either transport


def test_ref2va_audio_refs_beyond_advertised_max_are_refused(plugin, fake_server):
    """max_reference_audios=1: same gate on the audio kind."""
    p = _conds_provider(plugin, fake_server)
    res = p.generate("speak", model="MiniMax-H3",
                     reference_image_urls=["https://example.org/a.png"],
                     reference_audio_urls=["https://example.org/v1.wav",
                                           "https://example.org/v2.wav"])
    assert res["success"] is False and res["error_type"] == "invalid_request"
    assert "reference_audio_urls" in res["error"] and "at most 1" in res["error"]
    assert not fake_server.create_calls and not fake_server.create_multipart  # nothing may reach the server on either transport


def test_conditions_pair_gate_rejects_a_malformed_pair():
    """Negative control for the harness: ``_unknown_conditions`` is the only
    thing between a wrong ref2va payload and a green test, and a gate that
    never fires is decoration. Each docs-forbidden shape must trip it —
    including the two the client currently relies on never producing: an
    orphan/absent conditions and a frame_index on a reference."""
    from _video_plugin_harness import _unknown_conditions

    legal = {"task": "ref2va", "conditions":
             [{"type": "image", "uri": "https://e.org/a.png", "role": "reference"},
              {"type": "image", "uri": "https://e.org/z.png",
               "role": "keyframe", "frame_index": -1}]}
    assert _unknown_conditions(legal) is None, "the legal hybrid pair must pass"
    assert _unknown_conditions({}) is None, "no pair at all is not this gate's case"

    def _ref(role="reference", **extra):
        return {"type": "image", "uri": "https://e.org/a.png", "role": role, **extra}

    bad = {
        "orphan task": {"task": "ref2va"},
        "orphan conditions": {"conditions": [_ref()]},
        "unknown task": {"task": "ref99", "conditions": [_ref()]},
        "conditions not a list": {"task": "ref2va", "conditions": {"uri": "x"}},
        "condition not an object": {"task": "ref2va", "conditions": ["https://e/a.png"]},
        "unknown type": {"task": "ref2va", "conditions":
                         [{"type": "text", "uri": "https://e/a.png", "role": "reference"}]},
        "unknown role": {"task": "ref2va", "conditions":
                         [{"type": "image", "uri": "https://e/a.png", "role": "subject"}]},
        "empty uri": {"task": "ref2va", "conditions":
                      [{"type": "image", "uri": "", "role": "reference"}]},
        "frame_index on a reference": {"task": "ref2va", "conditions":
                                       [_ref(frame_index=0)]},
        "keyframe without frame_index": {"task": "ref2va", "conditions": [_ref("keyframe")]},
        "keyframe index outside 0/-1": {"task": "ref2va", "conditions":
                                        [_ref("keyframe", frame_index=2)]},
        "ref2va with keyframes only": {"task": "ref2va", "conditions":
                                       [_ref("keyframe", frame_index=0)]},
        "fl2va carrying a reference": {"task": "fl2va", "conditions": [_ref()]},
        "t2va carrying conditions": {"task": "t2va", "conditions": [_ref()]},
        "two task planes in one body": {"task": "ref2va", "task_type": "V2V",
                                        "conditions": [_ref()]},
    }
    for name, body in bad.items():
        assert _unknown_conditions(body), f"{name}: the strict gate let it through"
