"""The 0.8 per-node gpu_memory_utilization fraction-sum enforcement at resolve.

docs/design/media-serving.md §5 rule 1 + §8 Q6 ruling: free co-tenancy is
legal, and the ONLY hard placement rule is **fraction sum ≤ 0.8 per node**,
enforced. MEDIA 08 (t_22fbdbd5, "Recorded gaps (not fixed)") verified that
no code formed a per-node fraction sum: validate/resolve passed a
co-located oversubscription (image 0.25 + video 0.70 = 0.95 on one node)
silently, and the 0.8 survived as a template-authoring convention.
t_e44b9e68 turns the documented rule into a hard, named failure at
placement resolve time (template_intent.resolve).

Binding rulings this file pins (t_eb231482, DECISION-t_eb231482.md):
  1. the fam_pool double-provision guard stays first — the fraction-sum
     check only ever runs on placements that guard already permits;
  2. 0.8 is the hard bound, not a warning threshold;
  3. free co-tenancy stays legal: the fractions, not family exclusivity,
     bound a node — a node holding image+chat at 0.25+0.55 must resolve.

Style anchors test_media_4node_layouts.py: fake topology, 192.0.2.x
TEST-NET documentation addresses, injected coster, no sparkrun, no cluster.
"""

import glob
import os

import pytest
import yaml

import template_intent as ti
import recipe_cost as rc


# ── fake topology (same shape as test_media_4node_layouts' ) ─────────────────

class FakeNode:
    def __init__(self, ip, vram_free_gb=120.0):
        self.ip = ip
        self.vram_free_gb = vram_free_gb


class FakeTopo:
    def __init__(self, orchestrator, workers):
        self.orchestrator = orchestrator
        self.workers = workers


def _topo(n_workers=3, vram=120.0):
    # 192.0.2.x TEST-NET range — same documentation placeholder every other
    # template test file in this dir uses.
    return FakeTopo(FakeNode("192.0.2.1"),
                    [FakeNode(f"192.0.2.{2+i}", vram) for i in range(n_workers)])


def _coster(per_gpu=30.0, fits=True, tp=1):
    return lambda recipe: rc.RecipeCost(recipe, per_gpu_total_gb=per_gpu,
                                        fits=fits, tensor_parallel=tp)


def _tpl(families, orchestrator="o.yaml"):
    return ti.ClusterTemplate.from_dict({
        "name": "frac", "orchestrator": orchestrator, "families": families})


def _model(recipe, frac=None, **kw):
    d = {"recipe": recipe}
    if frac is not None:
        d["gpu_memory_utilization"] = frac
    d.update(kw)
    return d


TEMPLATE_GLOB = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "..", "templates", "*", "*.yaml")


# ── the red-first case: image 0.25 + video 0.70 forced onto one node ────────

class TestOversubscribedNodeRefused:

    def test_image_plus_video_on_one_node_fails_named(self):
        # One family, two models, workers: 1 — the tp==1 multi-model branch
        # co-locates both models on the single node. Before t_e44b9e68 this
        # resolved silently: 0.25 + 0.70 = 0.95 on 192.0.2.2, no code summed
        # it (MEDIA 08 gap).
        tpl = _tpl([{"name": "media", "workers": 1, "models": [
            _model("img.yaml", 0.25, kind="image"),
            _model("vid.yaml", 0.70, kind="video")]}])
        with pytest.raises(ti.TemplateIntentError) as ei:
            ti.resolve(tpl, _topo(1), _coster=_coster())
        msg = str(ei.value)
        # Names the node...
        assert "192.0.2.2" in msg
        # ...the per-node sum...
        assert "0.95" in msg
        # ...and both contributing units.
        assert "img" in msg and "vid" in msg
        assert "per-node cap" in msg

    def test_colocation_across_families_via_explicit_nodes_fails_named(self):
        # Two families, no shared pool — explicit `nodes:` are the only way
        # the fam_pool guard PERMITS a cross-family node share. The image
        # family names a span member of the tp=2 video family, so the check
        # must credit a tp span's fraction to EVERY node in the span, not
        # just the primary.
        tpl = ti.ClusterTemplate.from_dict({
            "name": "frac2", "version": 3, "orchestrator": "o.yaml",
            "families": [
                {"name": "video", "nodes": ["192.0.2.2", "192.0.2.3"],
                 "models": [_model("vid.yaml", 0.70, kind="video", tp=2)]},
                {"name": "image", "nodes": ["192.0.2.3"],
                 "models": [_model("img.yaml", 0.25, kind="image")]},
            ]})
        with pytest.raises(ti.TemplateIntentError) as ei:
            ti.resolve(tpl, _topo(2), _coster=_coster())
        msg = str(ei.value)
        assert "192.0.2.3" in msg          # the SPAN PEER is the oversubscribed node
        assert "0.95" in msg
        assert "per-node cap" in msg


# ── the bound itself: ≤ 0.8 resolves, > 0.8 fails ────────────────────────────

class TestBoundIsHard:

    def test_sum_exactly_08_resolves(self):
        # colocated-dual's shape: two A3B-FP8 units at 0.4 each — the sum is
        # the cap, not over it. The templates/README example.
        tpl = _tpl([{"name": "dual", "workers": 1, "models": [
            _model("a.yaml", 0.4), _model("b.yaml", 0.4)]}])
        plan = ti.resolve(tpl, _topo(1), _coster=_coster())
        assert [u.node for u in plan.families[0].units] == \
            ["192.0.2.2", "192.0.2.2"]

    def test_float_noise_at_the_cap_resolves(self):
        # 0.25 + 0.55 is not a legal-exact float sum; an author who states a
        # 0.8 budget must not lose to binary noise.
        tpl = _tpl([{"name": "mix", "workers": 1, "models": [
            _model("img.yaml", 0.25, kind="image"),
            _model("chat.yaml", 0.55)]}])
        ti.resolve(tpl, _topo(1), _coster=_coster())

    def test_single_unit_over_the_cap_fails_named(self):
        # 0.8 bounds the NODE, not the co-location count: a solo unit may
        # not claim 0.9 either (the remainder is headroom, not slack —
        # flash-next-all header).
        tpl = _tpl([{"name": "hog", "workers": 1,
                     "models": [_model("big.yaml", 0.9)]}])
        with pytest.raises(ti.TemplateIntentError) as ei:
            ti.resolve(tpl, _topo(1), _coster=_coster())
        assert "0.9" in str(ei.value)
        assert "per-node cap" in str(ei.value)

    def test_undeclared_fractions_are_not_counted(self):
        # None = recipe default wins; a number never stated cannot be
        # summed. Two co-located undeclared units stay the pre-check
        # behavior exactly.
        tpl = _tpl([{"name": "plain", "workers": 1,
                     "models": ["a.yaml", "b.yaml"]}])
        plan = ti.resolve(tpl, _topo(1), _coster=_coster())
        assert len(plan.families[0].units) == 2

    def test_free_cotenancy_across_nodes_still_resolves(self):
        # §8 Q6: free co-tenancy is legal — one 0.25 image and one 0.55 chat
        # on SEPARATE nodes resolve with nothing said about kinds.
        tpl = ti.ClusterTemplate.from_dict({
            "name": "coten", "orchestrator": "o.yaml",
            "families": [
                {"name": "image", "workers": 1,
                 "models": [_model("img.yaml", 0.25, kind="image")]},
                {"name": "coding", "workers": "remaining",
                 "models": [_model("chat.yaml", 0.55)]},
            ]})
        plan = ti.resolve(tpl, _topo(2), _coster=_coster())
        assert len(plan.all_units) == 3    # orch + image + coding


# ── guard ordering: the double-provision guard stays first ──────────────────

class TestGuardOrdering:
    """Binding ruling 1: this check may not preempt or reorder the existing
    fam_pool double-provision guard — an occupied fleet still fails with the
    blocker-named 'no available worker nodes' error, byte-identical."""

    def test_occupied_fleet_still_fails_with_blocked_message(self):
        tpl = _tpl([
            {"name": "coding", "workers": 1, "models": [_model("c.yaml", 0.7)]},
            {"name": "image", "workers": 1,
             "models": [_model("img.yaml", 0.25, kind="image")]},
        ])
        reserved = {"192.0.2.2": {"kind": "worker", "family": "coding",
                                 "model": "c"}}
        with pytest.raises(ti.TemplateIntentError) as ei:
            ti.resolve(tpl, _topo(1), _coster=_coster(), reserved=reserved)
        msg = str(ei.value)
        assert msg.startswith("family 'image': no available worker nodes")
        assert "blocked=192.0.2.2->coding" in msg
        assert "per-node cap" not in msg  # fam_pool guard won first


# ── shipped templates keep resolving, unperturbed ───────────────────────────

class TestShippedTemplatesUnaffected:

    def test_no_shipped_template_trips_the_fraction_sum_check(self):
        # Free wide-open fakes (8 workers, 1 TB free each, every recipe fits):
        # the ONLY resolve failure any shipped template may now report that
        # it did not before is the fraction-sum error — and none may.
        offenders = []
        for path in sorted(glob.glob(TEMPLATE_GLOB)):
            with open(path) as f:
                tpl = ti.ClusterTemplate.from_dict(yaml.safe_load(f))
            try:
                ti.resolve(tpl, _topo(8), _coster=_coster(per_gpu=1.0))
            except ti.TemplateIntentError as e:
                if "per-node cap" in str(e):
                    offenders.append((os.path.basename(path), str(e)))
        assert offenders == []
