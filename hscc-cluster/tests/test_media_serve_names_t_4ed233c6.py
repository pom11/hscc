# -*- coding: utf-8 -*-
"""Extra cases for t_4ed233c6: serve-name / provider-alias scope (appended to
the 4-node layout file's suite by design; kept separate so the diff surface
is one new test topic per file). Pins the two render-layer fixes:

1. A MEDIA unit's rendered serve command advertises its CONCRETE name only —
   never `worker-model`/`orchestrator-model` (those are chat aliases; a
   diffusion backend answering one is §3's forbidden lie). CHAT units are
   byte-identical to before (both aliases under uniform_pool).
2. uniform_pool's structural recipe check binds CHAT units only — a template
   may mix one chat recipe + a media recipe (this is what the two
   4node-media-* templates are); two different CHAT recipes still error.
"""

import template_intent as ti
import cluster_template as ct


def _media_unit():
    u = ti.ResolvedUnit(role="worker", family="video",
                        recipe="r-media.yaml", model="ltx-video-sgld",
                        nodes=["192.0.2.4"], port=8003, tp=1, pp=1,
                        gpu_memory_utilization=0.70, kind="video")
    return u


def _chat_unit(port=8000):
    return ti.ResolvedUnit(role="worker", family="coding", recipe="r.yaml",
                           model="hibrid48-v52-fleet-vllm",
                           nodes=["192.0.2.2"], port=port, tp=1, pp=1,
                           kind="chat")


class TestServeNames:

    def test_media_unit_advertises_concrete_name_only(self):
        plan = type("P", (), {"uniform_pool": True})()
        assert ct._unit_serve_names(_media_unit(), plan) == ""
        cmd = ct._render_serve_cmd("c", "192.0.2.4", 8003, "r-media.yaml",
                                   alias="", tp=1, model="ltx-video-sgld")
        i = cmd.index("--served-model-name")
        assert cmd[i + 1] == "r-media"
        assert "worker-model" not in " ".join(cmd)

    def test_chat_unit_render_unchanged_under_uniform_pool(self):
        plan = type("P", (), {"uniform_pool": True})()
        u = _chat_unit()
        assert ct._unit_serve_names(u, plan) == "worker-model orchestrator-model"
        cmd = ct._render_serve_cmd("c", "192.0.2.2", 8000, "r.yaml",
                                   alias="worker-model orchestrator-model",
                                   tp=1, model="m")
        i = cmd.index("--served-model-name")
        # byte-identical to the pre-change f"{concrete} {alias}" render
        assert cmd[i + 1] == "r worker-model orchestrator-model"

    def test_media_family_provider_uses_concrete_name(self):
        plan = type("P", (), {"uniform_pool": True, "orchestrator": None})()
        fam = type("F", (), {"units": [_media_unit()]})()
        assert ct._family_provider_alias(fam, plan) == "ltx-video-sgld"
        fam_chat = type("F", (), {"units": [_chat_unit()]})()
        assert ct._family_provider_alias(fam_chat, plan) == "worker-model"
        assert ct._family_provider_alias(type("F", (), {"units": []})(),
                                         plan) == "worker-model"


class TestUniformPoolRecipeScope:

    def _raw_structural(self, name, monkeypatch):
        monkeypatch.setattr(ct, "CLUSTER_JSON",
                            ct.Path("/nonexistent/cluster.json"))
        monkeypatch.setattr("recipe_cost.recipe_exists", lambda r: True)
        return ct.validate_template(name, structural_only=True)["structural"]

    def test_mixed_chat_media_recipe_passes_structural(self, monkeypatch):
        res = self._raw_structural("4node-media-video", monkeypatch)
        assert res["ok"] is True, res["errors"]

    def test_two_chat_recipes_still_error(self):
        # Non-vacuity: the check still BINDS the chat pool — two chat
        # recipes under uniform_pool remain a hard structural error.
        bad = {"name": "x", "version": 4, "uniform_pool": True,
               "orchestrator": {"recipe": "a.yaml"},
               "families": [{"name": "f", "workers": 1,
                             "models": [{"recipe": "b.yaml"}]}]}
        tpl = ti.ClusterTemplate.from_dict(bad)
        errors, _w = ct._structural_validate(bad, tpl,
                                             recipe_exists=lambda r: True)
        assert any("uniform_pool" in e for e in errors), errors
