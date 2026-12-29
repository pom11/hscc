"""t_c618b57b — the bootstrap media-provider ENABLE, gated on serving shape.

Contract (media-4node-shape-t_5cb98093.md §6 + card decisions):

1. Gate-off is a HARD nothing: no media unit in serving.json and no opt-in
   means the media provider keys NEVER appear (a blind enable would
   advertise a dead capability and 400 "Invalid model name").
2. Gate-on writes come from the templates/media/<alias>.yaml files — no
   model literal lives in bootstrap.
3. Capabilities are per-model config, and the ltx-video truth stays
   T2V+I2V: supports_fl2va False + no reference counts >0 (the
   f2v/v2v/FLF2V refusal law).
4. Fill-empty: an operator's own video_gen value (incl. a foreign
   provider) is never clobbered.
5. _prune_cluster_plugins stays media-neutral (this card owns ENABLE only).

Hermetic like the rest of the suite: every serving.json read is pinned to
a tmp file, every config is a tmp file, and no test touches a real home.
"""

import copy
import json
import os
import sys

import pytest
import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import enable_plugins  # noqa: E402
import media_enable  # noqa: E402

REPO_TEMPLATES = media_enable.MEDIA_TEMPLATES_DIR

CHAT_UNITS = {"version": 2, "uniform_pool": True, "units": [
    {"id": "orch", "role": "orchestrator", "model": "hibrid48",
     "recipe": "r.yaml", "nodes": ["10.0.0.x"], "port": 8000},
    {"id": "family-coding-a", "role": "worker", "keepalive": True,
     "model": "hibrid48", "recipe": "r.yaml", "nodes": ["10.0.0.x"],
     "port": 8001, "tp": 1, "pp": 1, "family": "coding"},
]}

VIDEO_SERVING = {"version": 2, "uniform_pool": True, "units": [
    dict(CHAT_UNITS["units"][0]),
    {"id": "family-video-x", "role": "worker", "keepalive": True,
     "model": "ltx-video-sgld",
     "recipe": "~/.sparkrun-local/recipes/media/ltx-video-sgld.yaml",
     "nodes": ["10.0.0.x"], "port": 30004, "tp": 1, "pp": 1,
     "family": "video", "kind": "video"},
]}


def _serving(tmp_path, payload):
    p = tmp_path / "serving.json"
    p.write_text(json.dumps(payload))
    return str(p)


def _empty_env(monkeypatch):
    # No ambient opt-in/kill-switch from the runner's env.
    monkeypatch.delenv(media_enable.MEDIA_ENABLE_ENV, raising=False)


# ── 1. the gate ──────────────────────────────────────────────────────────

def test_gate_off_no_serving_file(tmp_path, monkeypatch):
    _empty_env(monkeypatch)
    allowed, reason, units = media_enable.media_gate(
        env={}, serving_path=str(tmp_path / "absent.json"))
    assert allowed is False and units == []
    assert "no media" in reason


def test_gate_off_chat_only_serving(tmp_path, monkeypatch):
    # The fleet's ACTUAL shape today: chat units only, kind absent. Absence
    # is the chat spelling (M4 omit-if-default) — gate must stay shut.
    _empty_env(monkeypatch)
    allowed, _, units = media_enable.media_gate(
        env={}, serving_path=_serving(tmp_path, CHAT_UNITS))
    assert allowed is False and units == []


def test_gate_corrupt_serving_reads_as_no_media(tmp_path, monkeypatch):
    _empty_env(monkeypatch)
    p = tmp_path / "serving.json"
    p.write_text("{not json")
    allowed, _, units = media_enable.media_gate(env={}, serving_path=str(p))
    assert allowed is False and units == []


def test_gate_on_video_unit(tmp_path, monkeypatch):
    _empty_env(monkeypatch)
    allowed, reason, units = media_enable.media_gate(
        env={}, serving_path=_serving(tmp_path, VIDEO_SERVING))
    assert allowed is True and len(units) == 1
    assert "1 media unit" in reason


def test_gate_kill_switch_beats_serving_unit(tmp_path, monkeypatch):
    # HSCC_MEDIA_ENABLE=0 obeys an operator pulling the plug WITHOUT
    # touching serving.json.
    allowed, reason, _ = media_enable.media_gate(
        env={media_enable.MEDIA_ENABLE_ENV: "0"},
        serving_path=_serving(tmp_path, VIDEO_SERVING))
    assert allowed is False
    assert "kill-switch" in reason


def test_gate_opt_in_forces_on_without_serving(tmp_path, monkeypatch):
    allowed, reason, units = media_enable.media_gate(
        env={media_enable.MEDIA_ENABLE_ENV: "1"},
        serving_path=str(tmp_path / "absent.json"))
    assert allowed is True and units == []
    assert "opt-in" in reason


# ── 2. unit -> alias -> template, single source ─────────────────────────

def test_alias_from_recipe_name_law():
    u = {"kind": "video",
         "recipe": "~/.sparkrun-local/recipes/media/ltx-video-sgld.yaml"}
    assert media_enable.media_alias(u) == "ltx-video"


def test_alias_none_without_recipe_is_never_a_guess():
    assert media_enable.media_alias({"kind": "video"}) is None


def test_real_template_is_the_source_of_the_model_id():
    # The repo's own ltx-video.yaml is the single source (card: no
    # duplicated literals) — the model id bootstrap will write is THIS:
    tpl = media_enable.media_template("ltx-video")
    assert tpl is not None
    assert tpl["model"] == "ltx-video"
    assert tpl["poll_interval_s"] == 5


def test_template_missing_reads_none_not_an_error():
    assert media_enable.media_template("no-such-alias") is None


# ── 3. the writer ────────────────────────────────────────────────────────

def test_gate_off_writes_nothing_at_all(tmp_path, monkeypatch):
    _empty_env(monkeypatch)
    cfg = {}
    rep = media_enable.ensure_media_provider(
        cfg, env={}, serving_path=_serving(tmp_path, CHAT_UNITS))
    assert rep["status"] == "gate-off"
    assert cfg == {}   # the whole point: the media keys never appear


def test_kill_switch_writes_nothing_even_with_unit(tmp_path, monkeypatch):
    cfg = {}
    rep = media_enable.ensure_media_provider(
        cfg, env={media_enable.MEDIA_ENABLE_ENV: "0"},
        serving_path=_serving(tmp_path, VIDEO_SERVING))
    assert rep["status"] == "gate-off" and cfg == {}


def test_video_unit_writes_full_surface(tmp_path, monkeypatch):
    _empty_env(monkeypatch)
    cfg = {}
    rep = media_enable.ensure_media_provider(
        cfg, env={},
        serving_path=_serving(tmp_path, VIDEO_SERVING),
        templates_dir=REPO_TEMPLATES)
    assert rep["status"] == "wired"
    vg = cfg["video_gen"]
    assert vg["provider"] == "openai_compat"
    assert vg["model"] == "ltx-video"
    oc = vg["openai_compat"]
    # base_url is the proxy constant, never a node host (media-serving §7)
    assert oc["base_url"] == enable_plugins.WORKER_PROXY_URL
    assert oc["api_key_env"] == "HSCC_PROXY_API_KEY"
    assert oc["poll_interval_s"] == 5
    # per-model capabilities (addendum §4), keyed by the SERVED id
    caps = oc["models"]["ltx-video"]["capabilities"]
    assert caps["supports_audio"] is True
    assert set(cfg["plugins"]["enabled"]) == {media_enable.VIDEO_PLUGIN_KEY}
    assert media_enable.VIDEO_TOOLSET in cfg["toolsets"]


def test_capabilities_per_model_and_refused_doors_stay_false(tmp_path, monkeypatch):
    _empty_env(monkeypatch)
    cfg = {}
    media_enable.ensure_media_provider(
        cfg, env={},
        serving_path=_serving(tmp_path, VIDEO_SERVING),
        templates_dir=REPO_TEMPLATES)
    caps = cfg["video_gen"]["openai_compat"]["models"]["ltx-video"]["capabilities"]
    # ltx-video today: T2V+I2V only. The extend/edit/FLF2V doors stay shut
    # (hscc_daemon/tests/test_video_f2v_extend_expected_but_skipped.py
    # pins the provider's refusal of exactly these wire fields).
    assert caps["supports_fl2va"] is False
    assert caps["max_reference_images"] == 0
    assert caps["max_reference_videos"] == 0
    assert caps["max_reference_audios"] == 0
    assert caps["modalities"] == ["text", "image"]


def test_idempotent_second_call_writes_nothing(tmp_path, monkeypatch):
    _empty_env(monkeypatch)
    cfg = {}
    kw = dict(env={}, serving_path=_serving(tmp_path, VIDEO_SERVING),
              templates_dir=REPO_TEMPLATES)
    media_enable.ensure_media_provider(cfg, **kw)
    after = copy.deepcopy(cfg)
    rep2 = media_enable.ensure_media_provider(cfg, **kw)
    assert rep2["status"] == "already-wired"
    assert rep2["wrote"] == []
    assert cfg == after


def test_operator_values_never_clobbered(tmp_path, monkeypatch):
    _empty_env(monkeypatch)
    cfg = {"video_gen": {"provider": "openai_compat", "model": "my-own-alias"}}
    media_enable.ensure_media_provider(
        cfg, env={},
        serving_path=_serving(tmp_path, VIDEO_SERVING),
        templates_dir=REPO_TEMPLATES)
    # operator model kept, missing keys still filled
    assert cfg["video_gen"]["model"] == "my-own-alias"
    assert cfg["video_gen"]["openai_compat"]["base_url"] \
        == enable_plugins.WORKER_PROXY_URL


def test_foreign_provider_kept_and_reported(tmp_path, monkeypatch):
    # provider: fal is a deliberate choice — the whole block stays
    # byte-identical and the status names it (never a silent skip).
    _empty_env(monkeypatch)
    cfg = {"video_gen": {"provider": "fal"}}
    before = copy.deepcopy(cfg)
    rep = media_enable.ensure_media_provider(
        cfg, env={},
        serving_path=_serving(tmp_path, VIDEO_SERVING),
        templates_dir=REPO_TEMPLATES)
    assert cfg == before
    assert rep["status"] == "foreign-provider-kept"
    # a kept foreign provider means NO plugin/toolset push either
    assert "plugins" not in cfg and "toolsets" not in cfg


def test_media_unit_without_template_named_not_guessed(tmp_path, monkeypatch):
    # A media unit whose alias has no templates/media file (a future
    # recipe) writes NOTHING for it — reported as no-templated-unit.
    _empty_env(monkeypatch)
    serving = json.loads(json.dumps(VIDEO_SERVING))
    serving["units"][1]["recipe"] = ("~/.sparkrun-local/recipes/media/"
                                     "brand-new-model-sgld.yaml")
    cfg = {}
    rep = media_enable.ensure_media_provider(
        cfg, env={}, serving_path=_serving(tmp_path, serving),
        templates_dir=REPO_TEMPLATES)
    assert rep["status"] == "no-templated-unit"
    assert cfg == {}


def test_image_unit_detected_but_no_plugin_surface(tmp_path, monkeypatch):
    # Design: image|video both PASS the gate, but hermes ships no images
    # plugin for us to enable — an image-only fleet gets a NAMED no-op.
    _empty_env(monkeypatch)
    serving = json.loads(json.dumps(VIDEO_SERVING))
    serving["units"][1].update(model="flux-klein-gen-sgld",
                               recipe="~/.sparkrun-local/recipes/media/"
                                       "flux-klein-gen-sgld.yaml",
                               kind="image")
    cfg = {}
    rep = media_enable.ensure_media_provider(
        cfg, env={}, serving_path=_serving(tmp_path, serving),
        templates_dir=REPO_TEMPLATES)
    assert rep["status"] == "image-only"
    assert cfg == {}


def test_env_opt_in_enables_from_templates_without_serving(tmp_path, monkeypatch):
    # HSCC_MEDIA_ENABLE=1 with no serving.json: the writer synthesizes its
    # units FROM the templates dir (ids still never literals).
    cfg = {}
    rep = media_enable.ensure_media_provider(
        cfg, env={media_enable.MEDIA_ENABLE_ENV: "1"},
        serving_path=str(tmp_path / "absent.json"),
        templates_dir=REPO_TEMPLATES)
    assert rep["status"] == "wired"
    assert cfg["video_gen"]["model"] == "ltx-video"
    assert "video_gen/openai_compat" in cfg["plugins"]["enabled"]


# ── 4. pruning stays media-neutral (enabling is this card; pruning is not) ──

def test_prune_cluster_plugins_leaves_media_key_alone():
    cfg = {"plugins": {"enabled": [
        "hscc-cluster", "sparkrun-hermes", "hscc-commands",
        "video_gen/openai_compat"]}}
    pruned = enable_plugins._prune_cluster_plugins(cfg, ["hscc-cluster"])
    assert "hscc-commands" in pruned and "sparkrun-hermes" in pruned
    assert "video_gen/openai_compat" in cfg["plugins"]["enabled"]


# ── 5. home-level writer: write discipline ───────────────────────────────

def test_for_home_missing_config_reported_not_created(tmp_path):
    rep = media_enable.ensure_media_provider_for_home(
        tmp_path / "no-home", env={}, serving_path=str(tmp_path / "absent.json"))
    assert rep["status"] == "no-config"
    assert not (tmp_path / "no-home").exists()


def test_for_home_writes_and_second_run_is_clean(tmp_path, monkeypatch):
    _empty_env(monkeypatch)
    home = tmp_path / "root"
    home.mkdir()
    (home / "config.yaml").write_text("plugins:\n  enabled: []\n")
    kw = dict(env={}, serving_path=_serving(tmp_path, VIDEO_SERVING),
              templates_dir=REPO_TEMPLATES)
    rep = media_enable.ensure_media_provider_for_home(str(home), **kw)
    assert rep["status"] == "wired"
    cfg = yaml.safe_load((home / "config.yaml").read_text())
    assert cfg["video_gen"]["model"] == "ltx-video"
    # a .bak of the ONLY pre-write state exists (backup-first house law)
    baks = [p for p in os.listdir(home) if p.startswith("config.yaml.bak")]
    assert baks
    rep2 = media_enable.ensure_media_provider_for_home(str(home), **kw)
    assert rep2["status"] == "already-wired" and rep2["wrote"] == []


def test_for_home_dry_run_writes_nothing(tmp_path, monkeypatch):
    _empty_env(monkeypatch)
    home = tmp_path / "root2"
    home.mkdir()
    (home / "config.yaml").write_text("plugins:\n  enabled: []\n")
    before = (home / "config.yaml").read_text()
    rep = media_enable.ensure_media_provider_for_home(
        str(home), dry_run=True, env={},
        serving_path=_serving(tmp_path, VIDEO_SERVING),
        templates_dir=REPO_TEMPLATES)
    assert rep["wrote"]  # the plan says it WOULD write
    assert (home / "config.yaml").read_text() == before


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
