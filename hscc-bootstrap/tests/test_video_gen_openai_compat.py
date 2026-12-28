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
    FAKE_MP4, fake_server, plugin, set_cfg, set_key)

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
    assert fake_server.create_calls[-1]["model"] == "video-top"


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
    assert len(fake_server.create_calls) == 1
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
    body = fake_server.create_calls[-1]
    assert body["prompt"] == "a cat"
    assert body["model"] == "Wan2.2-T2V-A14B"
    assert body["seconds"] == "5"            # OpenAI video API: seconds is a string
    assert body["size"] == "1280x720"        # tier x ratio
    assert body["seed"] == 42                # provider-extension fields ride flattened
    assert body["negative_prompt"] == "blur"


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
    assert "size" not in fake_server.create_calls[-1]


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
    assert fake_server.create_calls[-1]["reference_url"] == "https://example.org/frame.png"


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


def test_reference_image_urls_falls_back_to_first(plugin, fake_server):
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("animate", model="Wan2.2-T2V-A14B",
                     reference_image_urls=["https://example.org/a.png",
                                           "https://example.org/b.png"])
    assert res["success"] is True
    assert fake_server.create_calls[-1]["reference_url"] == "https://example.org/a.png"


def test_malformed_data_url_is_invalid_request(plugin):
    set_key(HSCC_PROXY_API_KEY=KEY)  # key present so we reach reference handling
    p = plugin.OpenAICompatVideoGenProvider()
    res = p.generate("animate", model="m", image_url="data:image/png;base64,!!!notbase64!!!")
    assert res["success"] is False
    assert res["error_type"] == "invalid_request"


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

def test_fl2va_sends_task_type_and_last_frame_url(plugin, fake_server):
    """AC1: end_image_url + fl2va-capable model => outbound body carries
    task_type=fl2va and the second-image field, first frame untouched."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("cat pans to owl", model="MiniMax-H3",
                     image_url="https://example.org/first.png",
                     end_image_url="https://example.org/last.png")
    assert res["success"] is True, res.get("error")
    body = fake_server.create_calls[-1]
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
    assert not fake_server.create_calls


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
    assert not fake_server.create_calls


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
    assert not fake_server.create_calls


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
    assert not fake_server.create_calls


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


def test_fl2va_bytes_first_frame_with_url_end_frame(plugin, fake_server):
    """input_reference multipart + extra_body fields ride the same form: a
    data:/local FIRST frame with an http(s) end frame ships working."""
    set_key(HSCC_PROXY_API_KEY=KEY)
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
    body = fake_server.create_calls[-1]
    assert "task_type" not in body and "last_frame_url" not in body
    assert body["reference_url"] == "https://example.org/first.png"
