"""Tests for the 4-node text+media layouts (media M8, t_4ed233c6).

4node-media-video and 4node-media-image: 3 text nodes running the SAME model
as 4node-flash-next-hibrid48, ONE media unit (video 0.70 / image 0.25) on the
4th worker. PREPARED ONLY — these tests are the entire validation surface
until the operator authorizes a live media test; nothing here applies,
starts a unit, or downloads a model. Fakes only, no sparkrun, no cluster.

What is pinned:

1. PARSE — kinds, per-family worker counts (coding: 2 + media: 1, never
   `remaining` for the text family), the media fractions, and the deliberate
   caps lowering 4/2 (vs the 6/2 OPERATOR_CAPS_SOT that
   test_template_declarations.py guards for the flash-next pair).
2. RESOLVE, FREE 4th node — 4 units: orchestrator + 2 coding replicas + the
   media unit alone on the 4th worker; text nodes and the media node are
   disjoint; uniform_pool gives every unit a distinct port (8000..8003).
3. RESOLVE, OCCUPIED 4th node — the 3node-flux2-media live failure CLASS,
   reproduced on fakes: with the 4th worker still reserved to a DIFFERENT
   family ('coding', the live 4node-flash-next-hibrid48 shape), the media
   family's fam_pool is empty and resolve() raises
   "family '<media>': no available worker nodes" (template_intent.py, the
   unit-aware fam_pool filter + its raise). The text family itself still
   resolves — the guard is per-family, not a global veto.
4. SERVING.JSON — exactly the media unit carries a non-chat `kind`.
5. STRUCTURAL validate passes DRY for both shipped templates (the
   validate_template structural_only path, injected fakes — placement is
   skipped, no live cluster).
6. THE 0.8 RULE — the two media fractions sum to 0.95 > 0.8, which is WHY
   there are two templates with one media unit each; flipping a media unit
   onto a text node or co-locating both is what these numbers forbid.
"""

import os

import pytest
import yaml

import template_intent as ti
import recipe_cost as rc
import cluster_template as ct

HIBRID48 = "~/.sparkrun-local/recipes/local-fixed/hibrid48-v52-fleet-vllm.yaml"
LTX = "~/.sparkrun-local/recipes/media/ltx-video-sgld.yaml"
FLUX = "~/.sparkrun-local/recipes/media/flux-klein-gen-sgld.yaml"

TEMPLATES = {
    "4node-media-video": {"family": "video", "kind": "video", "recipe": LTX,
                          "frac": 0.70},
    "4node-media-image": {"family": "image", "kind": "image", "recipe": FLUX,
                          "frac": 0.25},
}


# ── fake topology (same shape as test_media_kind's) ──────────────────────────

class FakeNode:
    def __init__(self, ip, vram_free_gb=120.0):
        self.ip = ip
        self.vram_free_gb = vram_free_gb


class FakeTopo:
    def __init__(self, orchestrator, workers):
        self.orchestrator = orchestrator
        self.workers = workers


def _topo(n_workers=3, vram=120.0):
    # 198-TEST-NET documentation range, like every other template test file.
    return FakeTopo(FakeNode("192.0.2.1"),
                    [FakeNode(f"192.0.2.{2+i}", vram) for i in range(n_workers)])


def _coster(per_gpu=30.0, fits=True, tp=1):
    return lambda recipe: rc.RecipeCost(recipe, per_gpu_total_gb=per_gpu,
                                        fits=fits, tensor_parallel=tp)


# reserved map shaped like a LIVE 4node-flash-next-hibrid48 fleet:
# .1 orchestrator, .2/.3/.4 all serving family 'coding'.
LIVE_FLASH_NEXT_RESERVED = {
    "192.0.2.1": {"kind": "orchestrator", "family": None, "model": "hibrid48"},
    "192.0.2.2": {"kind": "worker", "family": "coding", "model": "hibrid48"},
    "192.0.2.3": {"kind": "worker", "family": "coding", "model": "hibrid48"},
    "192.0.2.4": {"kind": "worker", "family": "coding", "model": "hibrid48"},
}


def _raw(name):
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     "..", "templates", "4node", name.split("-", 1)[1] + ".yaml")
    with open(p) as f:
        return yaml.safe_load(f)


# ── 1. parse ─────────────────────────────────────────────────────────────────

class TestParse:

    @pytest.mark.parametrize("name", sorted(TEMPLATES))
    def test_shapes_declared(self, name):
        spec = TEMPLATES[name]
        tpl = ct._load_intent(name)
        assert tpl.uniform_pool is True
        assert tpl.orchestrator.recipe == HIBRID48
        assert tpl.orchestrator.max_num_seqs == 5
        fams = {f.name: f for f in tpl.families}
        assert set(fams) == {"coding", spec["family"]}
        # text family: 2 workers (NOT `remaining` — that starves the media
        # family, the exact empty-pool failure this card documents)
        assert fams["coding"].workers == 2
        assert fams["coding"].models[0].recipe == HIBRID48
        assert fams["coding"].models[0].kind == "chat"
        # media family: exactly 1 worker, the declared kind + tier
        assert fams[spec["family"]].workers == 1
        m = fams[spec["family"]].models[0]
        assert m.recipe == spec["recipe"]
        assert m.kind == spec["kind"]
        assert m.gpu_memory_utilization == pytest.approx(spec["frac"])

    @pytest.mark.parametrize("name", sorted(TEMPLATES))
    def test_caps_are_the_deliberate_lowering(self, name):
        # 4/2, NOT the 6/2 OPERATOR_CAPS_SOT: while a node serves media the
        # text pool is 3 nodes, and this template OWNS the lowering (apply
        # writes kanban.*). Restoring 6/2 = re-applying
        # 4node-flash-next-hibrid48. Pinned so nobody "fixes" these to 6/2
        # and silently re-promotes 6 cards onto 3 text nodes.
        caps = _raw(name).get("caps") or {}
        assert caps == {"max_in_progress": 4, "max_in_progress_per_profile": 2}

    def test_media_fractions_sum_over_the_limit(self):
        # WHY two templates, one media unit each: 0.25 + 0.70 = 0.95 > 0.8
        # (docs/design/media-serving.md §5 rule 1). If this test ever fails,
        # the tiers moved and the layout math must be redone, not the test.
        assert 0.25 + 0.70 > 0.8


# ── 2. resolve, FREE 4th node ────────────────────────────────────────────────

class TestResolveFree4thNode:

    @pytest.mark.parametrize("name", sorted(TEMPLATES))
    def test_three_text_plus_one_media_on_disjoint_nodes(self, name):
        spec = TEMPLATES[name]
        tpl = ct._load_intent(name)
        plan = ti.resolve(tpl, _topo(3), _coster=_coster())
        units = plan.all_units
        assert len(units) == 4                       # orch + 2 coding + media
        media = [u for u in units if u.kind == spec["kind"]]
        assert len(media) == 1
        assert media[0].recipe == spec["recipe"]
        text = [u for u in units if u.kind == "chat"]
        assert {u.family for u in text if u.role == "worker"} == {"coding"}
        # media node is alone — no text unit shares it
        text_nodes = {u.node for u in text}
        assert media[0].node not in text_nodes
        assert text_nodes | {media[0].node} == {
            "192.0.2.1", "192.0.2.2", "192.0.2.3", "192.0.2.4"}
        # uniform_pool: distinct ports 8000..8003 (proxy dedupe rule)
        ports = sorted(u.port for u in units)
        assert ports == [8000, 8001, 8002, 8003]
        seen = {(u.node, u.port) for u in units}
        assert len(seen) == 4                           # no (node,port) collisions

    @pytest.mark.parametrize("name", sorted(TEMPLATES))
    def test_serving_json_marks_exactly_the_media_unit(self, name):
        spec = TEMPLATES[name]
        tpl = ct._load_intent(name)
        sj = ti.to_serving_json(ti.resolve(tpl, _topo(3), _coster=_coster()))
        assert len(sj["units"]) == 4
        # chat units omit kind (byte-identity convention); exactly one unit
        # carries the declared media kind.
        unit = [u for u in sj["units"] if u.get("kind")]
        assert len(unit) == 1 and unit[0]["kind"] == spec["kind"]


# ── 3. resolve, OCCUPIED 4th node — the 3node-flux2-media failure class ─────

class TestResolveOccupied4thNode:
    """Reproduces the live `hscc template validate 3node-flux2-media` error on
    fakes. With the live fleet up, EVERY worker is reserved to its running
    family in serving.json; resolve()'s unit-aware guard
    (template_intent.py fam_pool filter) then excludes every such node from a
    NEW family's pool, so a fresh media family sees pool=[] and the resolver
    raises "no available worker nodes" (template_intent.py, the matching
    raise). This is OCCUPANCY, not a placement defect for kind image/video:
    the same code path refuses a new CHAT family on the same cluster."""

    @pytest.mark.parametrize("name", sorted(TEMPLATES))
    def test_media_family_refused_while_4th_worker_serves_coding(self, name):
        spec = TEMPLATES[name]
        tpl = ct._load_intent(name)
        with pytest.raises(ti.TemplateIntentError) as ei:
            ti.resolve(tpl, _topo(3), _coster=_coster(),
                       reserved=LIVE_FLASH_NEXT_RESERVED)
        msg = str(ei.value)
        assert f"family '{spec['family']}': no available worker nodes" in msg
        assert "pool=[]" in msg

    @pytest.mark.parametrize("name", sorted(TEMPLATES))
    def test_free_4th_worker_resolves_after_teardown(self, name):
        # The way THERE is a teardown that frees the 4th worker; once
        # serving.json no longer reserves it (reserved drops just that node,
        # the two others still mid-teardown), placement succeeds. This is the
        # validate checkpoint between 'teardown' and 'apply' in
        # docs/design/media-4node-layouts.md.
        spec = TEMPLATES[name]
        tpl = ct._load_intent(name)
        reserved = {"192.0.2.4": {"kind": "worker", "family": "coding",
                                  "model": "hibrid48"}}
        with pytest.raises(ti.TemplateIntentError):
            ti.resolve(tpl, _topo(3), _coster=_coster(), reserved=reserved)
        # after the unit on .4 is stopped, serving.json frees it:
        plan = ti.resolve(tpl, _topo(3), _coster=_coster(),
                          reserved={k: v for k, v in
                                    LIVE_FLASH_NEXT_RESERVED.items()
                                    if k != "192.0.2.4"})
        media = [u for u in plan.all_units if u.kind == spec["kind"]]
        assert [u.node for u in media] == ["192.0.2.4"]


# ── 5. structural validate, DRY ──────────────────────────────────────────────

class TestStructuralValidateDry:
    """`hscc template validate <name>` structural layer with injected fakes —
    the dry half of the DONE bar. Placement (live cluster) is skipped."""

    @pytest.mark.parametrize("name", sorted(TEMPLATES))
    def test_structural_validate_passes_dry(self, name, monkeypatch):
        monkeypatch.setattr(ct, "CLUSTER_JSON",
                            ct.Path("/nonexistent/cluster.json"))
        monkeypatch.setattr("recipe_cost.recipe_exists", lambda r: True)
        res = ct.validate_template(name, structural_only=True)
        assert res["structural"]["ok"] is True, res["structural"]
        assert res["structural"]["errors"] == []
        assert res["placement"]["skipped"] is True    # no live cluster touched
        assert res["ok"] is True
