"""Tests for template_intent.py — topology-free intent schema + resolve (D16/D17)."""

import os
import shutil
from dataclasses import dataclass

import pytest

import template_intent as ti
import recipe_cost as rc


# ── fake topology (mimics discovery.ClusterTopology) ─────────────────────────

@dataclass
class FakeNode:
    ip: str
    vram_free_gb: float = 120.0


@dataclass
class FakeTopo:
    orchestrator: FakeNode
    workers: list


def _topo(n_workers=3, vram=120.0):
    return FakeTopo(orchestrator=FakeNode("192.0.2.1"),
                    workers=[FakeNode(f"192.0.2.{2+i}", vram) for i in range(n_workers)])


def _coster(per_gpu=30.0, fits=True, tp=1):
    return lambda recipe: rc.RecipeCost(recipe, per_gpu_total_gb=per_gpu,
                                        fits=fits, tensor_parallel=tp)


# ── schema parsing ───────────────────────────────────────────────────────────

class TestSchema:
    def test_minimal(self):
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": {"recipe": "orch.yaml"}})
        assert t.name == "x" and t.orchestrator.recipe == "orch.yaml"
        assert t.families == []

    def test_model_shorthand_string(self):
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": "orch.yaml",
            "families": [{"name": "coding", "models": ["m.yaml"], "workers": "all"}]})
        assert t.families[0].models[0].recipe == "m.yaml"

    def test_rejects_legacy_orchestrator_node(self):
        with pytest.raises(ti.TemplateIntentError) as e:
            ti.ClusterTemplate.from_dict({
                "name": "x", "orchestrator": {"recipe": "o.yaml"},
                "orchestrator_node": "192.0.2.244"})
        assert "topology-free" in str(e.value)

    def test_rejects_legacy_family_nodes_and_port(self):
        with pytest.raises(ti.TemplateIntentError) as e:
            ti.ClusterTemplate.from_dict({
                "name": "x", "orchestrator": {"recipe": "o.yaml"},
                "families": [{"name": "c", "models": ["m.yaml"],
                              "nodes": ["192.0.2.246"],
                              "proxy": {"port": 4001}}]})
        msg = str(e.value)
        assert "nodes" in msg and "port" in msg

    def test_workers_must_be_valid(self):
        with pytest.raises(ti.TemplateIntentError):
            ti.ClusterTemplate.from_dict({
                "name": "x", "orchestrator": "o.yaml",
                "families": [{"name": "c", "models": ["m.yaml"], "workers": "some"}]})

    def test_family_needs_models(self):
        with pytest.raises(ti.TemplateIntentError):
            ti.ClusterTemplate.from_dict({
                "name": "x", "orchestrator": "o.yaml",
                "families": [{"name": "c", "models": []}]})


# ── resolve ──────────────────────────────────────────────────────────────────

class TestResolve:
    def test_orchestrator_maps_to_gateway(self):
        t = ti.ClusterTemplate.from_dict({"name": "x", "orchestrator": "o.yaml"})
        plan = ti.resolve(t, _topo(), _coster=_coster())
        assert plan.orchestrator.node == "192.0.2.1"
        assert plan.orchestrator.port == 8000

    def test_family_all_workers_mapped(self):
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": "o.yaml",
            "families": [{"name": "coding", "models": ["m.yaml"], "workers": "all"}]})
        plan = ti.resolve(t, _topo(3), _coster=_coster())
        fam = plan.families[0]
        assert fam.proxy_port == 4000
        assert {u.node for u in fam.units} == {"192.0.2.2", "192.0.2.3", "192.0.2.4"}
        assert all(u.port == 8000 for u in fam.units)   # one model/node → :8000

    def test_worker_count_limits(self):
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": "o.yaml",
            "families": [{"name": "c", "models": ["m.yaml"], "workers": 2}]})
        plan = ti.resolve(t, _topo(3), _coster=_coster())
        assert len(plan.families[0].units) == 2

    def test_two_models_one_family_colocate_distinct_ports(self):
        # one worker, two small models → co-located on distinct ports
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": "o.yaml",
            "families": [{"name": "c", "models": ["a.yaml", "b.yaml"], "workers": 1}]})
        plan = ti.resolve(t, _topo(1, vram=120), _coster=_coster(per_gpu=30))
        ports = sorted(u.port for u in plan.families[0].units)
        assert ports == [8000, 8001]
        assert len({u.node for u in plan.families[0].units}) == 1   # same node

    def test_every_proxy_family_resolves_to_the_one_gateway_port(self):
        """sparkrun keeps ONE gateway per cache dir, so a proxy family must not
        get a port of its own.

        A second port was only ever a refusal waiting: sparkrun's gateway state
        dir has no port in it and its liveness check is port-agnostic, so the
        second family's ``proxy start`` fails and its consumers end up with a
        URL on a port nothing bound. Every proxy family therefore resolves to
        ``base_proxy_port`` — the live gateway's address.
        """
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": "o.yaml",
            "families": [
                {"name": "coding", "models": ["a.yaml"], "workers": 1},
                {"name": "vision", "models": ["b.yaml"], "workers": "remaining"}]})
        plan = ti.resolve(t, _topo(3), _coster=_coster())
        assert [f.proxy_port for f in plan.families] == [4000, 4000]

    def test_explicit_nodes_proxy_families_share_it_too(self):
        """The explicit-``nodes:`` branch mints proxy_port on its own code path
        — it must resolve to the same single gateway port, not drift back to a
        per-family counter."""
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "version": 3,
            "orchestrator": {"recipe": "o.yaml", "nodes": ["192.0.2.1"]},
            "families": [
                {"name": "coding", "models": ["a.yaml"], "nodes": ["192.0.2.2"]},
                {"name": "vision", "models": [{"recipe": "b.yaml", "tp": 2}],
                 "nodes": ["192.0.2.3", "192.0.2.4"]}]})
        plan = ti.resolve(t, _topo(3), _coster=_coster())
        assert [f.proxy_port for f in plan.families] == [4000, 4000]

    def test_proxy_false_family_still_resolves_to_no_gateway(self):
        """Collapsing the ports must not erase the OTHER half of the field:
        ``None`` still means "this family has no gateway" (its consumers fall
        back to a concrete endpoint)."""
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": "o.yaml",
            "families": [
                {"name": "coding", "models": ["a.yaml"], "workers": 1,
                 "proxy": False},
                {"name": "vision", "models": ["b.yaml"], "workers": "remaining"}]})
        plan = ti.resolve(t, _topo(3), _coster=_coster())
        assert [f.proxy_port for f in plan.families] == [None, 4000]

    def test_remaining_excludes_claimed(self):
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": "o.yaml",
            "families": [
                {"name": "coding", "models": ["a.yaml"], "workers": 1},
                {"name": "vision", "models": ["b.yaml"], "workers": "remaining"}]})
        plan = ti.resolve(t, _topo(3), _coster=_coster())
        coding_nodes = {u.node for u in plan.families[0].units}
        vision_nodes = {u.node for u in plan.families[1].units}
        assert coding_nodes.isdisjoint(vision_nodes)
        assert len(vision_nodes) == 2     # the 2 not claimed by coding

    def test_overcommit_raises(self):
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": "o.yaml",
            "families": [{"name": "c", "models": ["a.yaml", "b.yaml"], "workers": 1}]})
        with pytest.raises(ti.TemplateIntentError):
            ti.resolve(t, _topo(1, vram=50), _coster=_coster(per_gpu=40))  # 80>50

    def test_no_workers_raises(self):
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": "o.yaml",
            "families": [{"name": "c", "models": ["a.yaml"], "workers": "all"}]})
        with pytest.raises(ti.TemplateIntentError):
            ti.resolve(t, _topo(0), _coster=_coster())


# ── serving.json ─────────────────────────────────────────────────────────────

class TestServingJson:
    def test_units_carry_ports(self):
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": "o.yaml",
            "families": [{"name": "c", "models": ["a.yaml", "b.yaml"], "workers": 1}]})
        plan = ti.resolve(t, _topo(1), _coster=_coster(per_gpu=30))
        sj = ti.to_serving_json(plan)
        assert sj["version"] == 2
        workers = [u for u in sj["units"] if u["role"] == "worker"]
        assert len(workers) == 2
        assert all(w["keepalive"] and "port" in w for w in workers)
        assert sorted(w["port"] for w in workers) == [8000, 8001]
        # unique ids even when co-located (id includes port)
        assert len({w["id"] for w in workers}) == 2


# ── shipped node-count templates REALLY fit (real recipe_cost, real files) ───

#: Opt-in gate for the ONE test in this suite that must exec the operator's real
#: `sparkrun show` (its VRAM estimator is the only source of real per-GPU costs).
#: t_be4b94ca: the suite must never reach the live CLI — the sparkrun fence blocks
#: it — so this leg is opt-in (`HSCC_LIVE_SPARKRUN_TESTS=1`) and the hermetic
#: variant below is what runs by default.
_LIVE_SPARKRUN = os.environ.get("HSCC_LIVE_SPARKRUN_TESTS") == "1" and shutil.which("sparkrun")


@pytest.mark.skipif(not _LIVE_SPARKRUN,
                    reason="execs the operator's real `sparkrun show` VRAM estimator; "
                           "opt in with HSCC_LIVE_SPARKRUN_TESTS=1 (t_be4b94ca fence)")
def test_all_shipped_templates_resolve_and_fit():
    """Every templates/Nnode/*.yaml must resolve against an N-node cluster using
    the REAL sparkrun-show VRAM cost (recipe files exist) — proving they can
    actually be deployed, not just parse."""
    import glob, os, yaml
    import cluster_template as ct
    files = sorted(glob.glob(os.path.join(os.path.dirname(__file__), "..",
                                          "templates", "*node", "*.yaml")))
    assert files, "no node-count templates found"
    for f in files:
        nnode = int(os.path.basename(os.path.dirname(f)).replace("node", ""))
        name = yaml.safe_load(open(f))["name"]
        tpl = ct._load_intent(name)
        topo = FakeTopo(FakeNode("192.0.2.1"),
                        [FakeNode(f"192.0.2.{2+i}") for i in range(nnode - 1)])
        plan = ti.resolve(tpl, topo)              # real recipe_cost (files on disk)
        assert ct.validate_resolved_plan(plan) == [], f"{name} did not validate"


def test_all_shipped_templates_resolve_and_fit_hermetically(monkeypatch):
    """Default-run twin of the leg above: same files, same N-node topologies,
    same placement/validate math — but with VRAM cost and recipe existence
    supplied by fakes, so no live `sparkrun show` is exec'd (t_be4b94ca fence).

    What it still proves: every shipped node-count template PARSES, RESOLVES
    onto its N-node topology without a placement error, and produces a plan with
    no (node,port) collision and a proxy-bearing endpoint family.
    What it does NOT prove (the opt-in leg's job): that the REAL per-GPU VRAM
    cost of those recipes fits on a GB10.
    """
    import glob, os, yaml
    import cluster_template as ct
    files = sorted(glob.glob(os.path.join(os.path.dirname(__file__), "..",
                                          "templates", "*node", "*.yaml")))
    assert files, "no node-count templates found"
    # Existence without a subprocess: every shipped recipe token is a path.
    monkeypatch.setattr("recipe_cost.Path.is_file", lambda self: True)
    for f in files:
        nnode = int(os.path.basename(os.path.dirname(f)).replace("node", ""))
        name = yaml.safe_load(open(f))["name"]
        tpl = ct._load_intent(name)
        topo = FakeTopo(FakeNode("192.0.2.1"),
                        [FakeNode(f"192.0.2.{2+i}") for i in range(nnode - 1)])
        plan = ti.resolve(tpl, topo, _coster=_coster(per_gpu=30.0))
        assert ct.validate_resolved_plan(plan) == [], f"{name} did not validate"
        # every unit landed on a node of THIS topology, none invented
        nodes = {u.node for fam in plan.families for u in fam.units}
        assert nodes <= {f"192.0.2.{1 + i}" for i in range(nnode)}, f"{name}: stray node"


# ── multi-node tp spanning ───────────────────────────────────────────────────

class TestMultiNodeTP:
    """tp>1 must claim a real span of nodes, not silently run on one GPU."""

    def test_orchestrator_tp2_claims_two_nodes_and_shrinks_pool(self):
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": {"recipe": "o.yaml", "tp": 2},
            "families": [{"name": "coding", "models": ["m.yaml"],
                          "workers": "remaining"}]})
        plan = ti.resolve(t, _topo(n_workers=3), _coster=_coster())
        # orchestrator spans its own node + 1 worker taken from the pool front
        assert plan.orchestrator.nodes == ["192.0.2.1", "192.0.2.2"]
        assert plan.orchestrator.tp == 2
        # the borrowed worker must NOT also be handed to the family
        fam_nodes = {n for u in plan.families[0].units for n in u.nodes}
        assert "192.0.2.2" not in fam_nodes
        assert fam_nodes == {"192.0.2.3", "192.0.2.4"}

    def test_family_tp2_yields_one_spanning_unit_not_two(self):
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": {"recipe": "o.yaml"},
            "families": [{"name": "reasoning",
                          "models": [{"recipe": "big.yaml", "tp": 2}],
                          "workers": 2}]})
        plan = ti.resolve(t, _topo(n_workers=3), _coster=_coster())
        units = plan.families[0].units
        assert len(units) == 1, "tp=2 over 2 workers is ONE instance, not two"
        assert units[0].nodes == ["192.0.2.2", "192.0.2.3"]
        assert units[0].tp == 2

    def test_orchestrator_tp_exceeding_cluster_raises(self):
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": {"recipe": "o.yaml", "tp": 4}})
        with pytest.raises(ti.TemplateIntentError) as e:
            ti.resolve(t, _topo(n_workers=1), _coster=_coster())
        assert "tp=4" in str(e.value)

    def test_family_tp_exceeding_available_nodes_raises(self):
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": {"recipe": "o.yaml"},
            "families": [{"name": "reasoning",
                          "models": [{"recipe": "big.yaml", "tp": 4}],
                          "workers": "all"}]})
        with pytest.raises(ti.TemplateIntentError) as e:
            ti.resolve(t, _topo(n_workers=2), _coster=_coster())
        assert "tp=4" in str(e.value)

    def test_span_vram_checked_on_every_node(self):
        """A model that fits the first node but not the second must be refused."""
        topo = FakeTopo(orchestrator=FakeNode("192.0.2.1"),
                        workers=[FakeNode("192.0.2.2", 120.0),
                                 FakeNode("192.0.2.3", 10.0)])
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": {"recipe": "o.yaml"},
            "families": [{"name": "reasoning",
                          "models": [{"recipe": "big.yaml", "tp": 2}],
                          "workers": 2}]})
        with pytest.raises(ti.TemplateIntentError) as e:
            ti.resolve(t, topo, _coster=_coster(per_gpu=76.16))
        assert "192.0.2.3" in str(e.value)

    def test_tp1_behavior_unchanged(self):
        """Regression: tp=1 still replicates one unit per node, nodes==[ip]."""
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": {"recipe": "o.yaml"},
            "families": [{"name": "coding", "models": ["m.yaml"],
                          "workers": "all"}]})
        plan = ti.resolve(t, _topo(n_workers=3), _coster=_coster())
        units = plan.families[0].units
        assert len(units) == 3
        assert all(len(u.nodes) == 1 and u.tp == 1 for u in units)
        assert plan.orchestrator.nodes == ["192.0.2.1"]

    def test_serving_json_emits_full_span(self):
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": {"recipe": "o.yaml", "tp": 2},
            "families": []})
        plan = ti.resolve(t, _topo(n_workers=2), _coster=_coster())
        js = ti.to_serving_json(plan)
        assert js["units"][0]["nodes"] == ["192.0.2.1", "192.0.2.2"]

    def test_validate_catches_collision_on_non_primary_span_node(self):
        """A conflict on the 2nd node of a span must not slip through."""
        u1 = ti.ResolvedUnit(role="orchestrator", family=None, recipe="o.yaml",
                             model="o", nodes=["192.0.2.1", "192.0.2.2"],
                             port=8000, tp=2, pp=1)
        u2 = ti.ResolvedUnit(role="worker", family="f", recipe="o.yaml",
                             model="m", nodes=["192.0.2.2"], port=8000, tp=1, pp=1)
        plan = ti.ResolvedPlan(template="x", orchestrator=u1,
                               families=[ti.ResolvedFamily("f", 4000, [u2])])
        errs = ti.validate_resolved(plan)
        assert any("collision" in e and "192.0.2.2" in e for e in errs)


# ── existing-span guard (exclude_nodes) ──────────────────────────────────────

class TestExistingSpanGuard:
    """A node that is ALREADY a tp peer of a live serving span must never be
    handed a new unit by resolve() (the plan/provision side of the
    double-provision bug)."""

    def test_span_member_excluded_from_pool_not_assigned_solo(self):
        """resolve() given exclude_nodes=[peer] drops it from the pool, so it is
        never assigned a solo (tp=1) unit."""
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": "o.yaml",
            "families": [{"name": "coding", "models": ["m.yaml"],
                          "workers": "all"}]})
        plan = ti.resolve(t, _topo(3), _coster=_coster(),
                          exclude_nodes={"192.0.2.4"})   # .4 is a live span peer
        fam_nodes = {u.node for u in plan.families[0].units}
        assert "192.0.2.4" not in fam_nodes               # never assigned
        assert fam_nodes == {"192.0.2.2", "192.0.2.3"}      # only truly-free workers

    def test_no_exclude_nodes_behavior_unchanged(self):
        """Without exclude_nodes, the pool is untouched (regression guard)."""
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": "o.yaml",
            "families": [{"name": "coding", "models": ["m.yaml"],
                          "workers": "all"}]})
        plan = ti.resolve(t, _topo(3), _coster=_coster())
        assert {u.node for u in plan.families[0].units} == \
            {"192.0.2.2", "192.0.2.3", "192.0.2.4"}

    def test_span_member_never_picked_as_tp_peer_of_new_span(self):
        """exclude_nodes also keeps a span member out of the peer slot of a NEW
        spanning unit (it can't be borrowed for orchestrator tp-spanning)."""
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": {"recipe": "o.yaml", "tp": 2},
            "families": [{"name": "coding", "models": ["m.yaml"],
                          "workers": "remaining"}]})
        plan = ti.resolve(t, _topo(3), _coster=_coster(),
                          exclude_nodes={"192.0.2.2"})
        # orchestrator spans its own node + a FREE worker (not the excluded peer)
        assert plan.orchestrator.nodes == ["192.0.2.1", "192.0.2.3"]
        assert "192.0.2.2" not in plan.orchestrator.nodes


# ── unit-aware reserved guard (re-apply idempotency) ─────────────────────────

class TestUnitAwareReserved:
    """resolve() must let a node back into the SAME unit it already serves
    (re-apply idempotency), while still refusing to hand it to a DIFFERENT
    unit. This replaces the blunt exclude-every-tp-peer approach, which emptied
    the pool on a re-apply of the same template (issue t_16dcceb4)."""

    def test_reserved_own_family_node_kept_for_reapply(self):
        """A node already serving family 'reasoning' as a tp peer stays in its
        own unit's pool — re-applying the same template does NOT drop it."""
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": {"recipe": "o.yaml", "tp": 2},
            "families": [{"name": "reasoning",
                          "models": [{"recipe": "big.yaml", "tp": 2}],
                          "workers": "remaining"}]})
        # 4-node cluster; serving.json records orch=[.1,.2], reasoning=[.3,.4].
        topo = FakeTopo(orchestrator=FakeNode("192.0.2.1"),
                        workers=[FakeNode(f"192.0.2.{2+i}") for i in range(3)])
        reserved = {
            "192.0.2.1": {"kind": "orchestrator", "family": None, "model": "o"},
            "192.0.2.2": {"kind": "orchestrator", "family": None, "model": "o"},
            "192.0.2.3": {"kind": "worker", "family": "reasoning", "model": "big"},
            "192.0.2.4": {"kind": "worker", "family": "reasoning", "model": "big"},
        }
        plan = ti.resolve(t, topo, _coster=_coster(), reserved=reserved)
        # orchestrator keeps its own tp peer .2 (same unit), NOT dropped.
        assert plan.orchestrator.nodes == ["192.0.2.1", "192.0.2.2"]
        assert len(plan.families[0].units) == 1
        # reasoning re-gets BOTH its tp=2 nodes.
        assert plan.families[0].units[0].nodes == ["192.0.2.3", "192.0.2.4"]
        assert plan.families[0].units[0].tp == 2

    def test_reserved_node_never_handed_to_different_family(self):
        """A node serving family 'vision' is never handed to family 'coding'
        (double-provision guard preserved)."""
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": "o.yaml",
            "families": [{"name": "coding", "models": ["m.yaml"],
                          "workers": "remaining"}]})
        topo = FakeTopo(orchestrator=FakeNode("192.0.2.1"),
                        workers=[FakeNode("192.0.2.2"), FakeNode("192.0.2.3"),
                                 FakeNode("192.0.2.4")])
        # .3 and .4 are currently serving family 'vision' — they must not be
        # reassigned to 'coding'. Only the free .2 is available.
        reserved = {
            "192.0.2.3": {"kind": "worker", "family": "vision", "model": "v"},
            "192.0.2.4": {"kind": "worker", "family": "vision", "model": "v"},
        }
        plan = ti.resolve(t, topo, _coster=_coster(), reserved=reserved)
        fam_nodes = {u.node for u in plan.families[0].units}
        assert fam_nodes == {"192.0.2.2"}          # reserved stays out of the pool
        assert "192.0.2.3" not in fam_nodes and "192.0.2.4" not in fam_nodes

    def test_reserved_worker_not_borrowed_as_orchestrator_peer(self):
        """A node serving a worker family can't be silently consumed as the
        orchestrator's tp peer over its live span."""
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": {"recipe": "o.yaml", "tp": 2},
            "families": [{"name": "vision", "models": ["v.yaml"], "tp": 1,
                          "workers": "remaining"}]})
        topo = FakeTopo(orchestrator=FakeNode("192.0.2.1"),
                        workers=[FakeNode("192.0.2.2"), FakeNode("192.0.2.3"),
                                 FakeNode("192.0.2.4")])
        # .3 is currently serving family 'vision'; orchestrator needs 1 peer.
        reserved = {"192.0.2.3": {"kind": "worker", "family": "vision", "model": "v"}}
        plan = ti.resolve(t, topo, _coster=_coster(), reserved=reserved)
        # orchestrator borrows a FREE worker (.2), not the live span member .3
        assert plan.orchestrator.nodes == ["192.0.2.1", "192.0.2.2"]
        assert "192.0.2.3" not in plan.orchestrator.nodes
        # vision family still gets its own node
        assert {u.node for u in plan.families[0].units} == {"192.0.2.3", "192.0.2.4"}


# ── schema v3: nodes / allow_colocation / routing (PARSING ONLY) ──────────────
# T1 (t_30b1e1ee) parses and carries the three optional v3 keys through the
# template model. It does NOT act on them — placement/routing/validation are
# later cards. Two invariants are enforced here:
#   * a v3 template exposes the keys when present
#   * omission is DISTINGUISHABLE from empty (None != []) because omission
#     means "do not touch" at apply time
#   * every shipped v2 template round-trips to byte-identical output (golden)

V3_FULL = {
    "name": "4node-dual-dsv4",
    "version": 3,
    "orchestrator": {
        "recipe": "~/.sparkrun-local/recipes/local-fixed/deepseek-v4-fp8-scitrera-hscc.yaml",
        "tp": 2,
        "nodes": ["192.0.2.244", "192.0.2.246"],
    },
    "families": [
        {
            "name": "reasoning",
            "nodes": ["192.0.2.247", "192.0.2.248"],
            "allow_colocation": False,
            "proxy": True,
            "models": [
                {"recipe": "~/.sparkrun-local/recipes/local-fixed/"
                           "deepseek-v4-fp8-scitrera-hscc.yaml",
                 "tp": 2}
            ],
        }
    ],
    "routing": {"delegation": "family-reasoning",
                "compaction": "orchestrator",
                "auxiliaries": "orchestrator"},
}


class TestOccupiedFleetPlacementError:
    """MEDIA 08 (t_22fbdbd5): the 3node-flux2-media draft's placement check
    failed on the live fleet with 'no available worker nodes (pool=[],
    claimed=[])' while BOTH workers sat occupied in serving.json — the
    message named nothing that explained itself, and read as a broken
    resolver. When a family's pool is empty because every worker is
    RESERVED by other families, the error must name the blockers."""

    def test_error_names_blocking_families_when_all_workers_reserved(self):
        t = ti.ClusterTemplate.from_dict({
            "name": "med", "orchestrator": "o.yaml",
            "families": [
                {"name": "image", "models": ["img.yaml"], "workers": 1},
                {"name": "video", "models": ["vid.yaml"], "workers": "remaining"}]})
        # Live fleet mirror: .2 serves 'coding', .3 serves 'fast'.
        reserved = {
            "192.0.2.2": {"kind": "worker", "family": "coding", "model": "c"},
            "192.0.2.3": {"kind": "worker", "family": "fast", "model": "f"},
        }
        with pytest.raises(ti.TemplateIntentError) as ei:
            ti.resolve(t, _topo(2), _coster=_coster(), reserved=reserved)
        msg = str(ei.value)
        assert "no available worker nodes" in msg
        # The whole point: the blocking lineage is NAMED, not left implicit
        # behind pool=[].
        assert "blocked=192.0.2.2->coding" in msg
        assert "blocked=192.0.2.3->fast" in msg

    def test_unoccupied_empty_pool_message_unchanged(self):
        """A cluster with NO workers at all keeps the old (pool=[], claimed=[])
        message with no blocked= tail — 'cluster has no workers' must stay
        distinguishable from 'workers exist but are occupied'
        (test_validate.py: validate must not lose the
        malformed-template vs broken-resolver vs occupied-fleet distinction)."""
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "orchestrator": "o.yaml",
            "families": [{"name": "coding", "models": ["m.yaml"],
                          "workers": "remaining"}]})
        with pytest.raises(ti.TemplateIntentError) as ei:
            ti.resolve(t, _topo(0), _coster=_coster())
        assert str(ei.value) == ("family 'coding': no available worker nodes "
                                 "(pool=[], claimed=[])")

    def test_shipped_flux2_media_resolves_idle_and_fails_named_on_occupied(self):
        """MEDIA 08 verdict pinned on the SHIPPED draft
        (templates/3node/flux2-media.yaml): the declaration is placeable —
        on 2 free workers image+video land one per node — and against a
        mirrored live 3node-balanced fleet it fails ONLY with the
        blocker-named error. The 0.25+0.70 fractions land on SEPARATE
        nodes and stay legal; the per-node fraction-sum cap
        (template_intent.check_node_fraction_sums, t_e44b9e68) only binds
        when a node's declared sum exceeds 0.8."""
        import yaml
        path = os.path.join(os.path.dirname(__file__), os.pardir,
                            "templates", "3node", "flux2-media.yaml")
        with open(path) as f:
            t = ti.ClusterTemplate.from_dict(yaml.safe_load(f))
        # Idle: 2 free workers resolve BOTH media families.
        plan = ti.resolve(t, _topo(2), _coster=_coster(per_gpu=40.0))
        nodes = {u.family: u.nodes[0] for fam in plan.families
                 for u in fam.units}
        assert nodes == {"image": "192.0.2.2", "video": "192.0.2.3"}
        # Occupied (3node-balanced mirror): first media family names blockers.
        reserved = {
            "192.0.2.2": {"kind": "worker", "family": "coding", "model": "c"},
            "192.0.2.3": {"kind": "worker", "family": "fast", "model": "f"},
        }
        with pytest.raises(ti.TemplateIntentError) as ei:
            ti.resolve(t, _topo(2), _coster=_coster(per_gpu=40.0),
                       reserved=reserved)
        msg = str(ei.value)
        assert msg.startswith("family 'image': no available worker nodes")
        assert "blocked=192.0.2.2->coding" in msg
        assert "blocked=192.0.2.3->fast" in msg


class TestSchemaV3:
    """v3 parsing — carries the keys through the model, does not act on them."""

    def test_full_v3_exposes_all_keys(self):
        t = ti.ClusterTemplate.from_dict(V3_FULL)
        assert t.version == 3
        # orchestrator nodes
        assert t.orchestrator.nodes == ["192.0.2.244", "192.0.2.246"]
        assert t.orchestrator.tp == 2
        # family nodes + allow_colocation
        fam = t.families[0]
        assert fam.name == "reasoning"
        assert fam.nodes == ["192.0.2.247", "192.0.2.248"]
        assert fam.allow_colocation is False
        assert fam.proxy is True
        assert fam.models[0].tp == 2
        # routing block
        assert t.routing == {"delegation": "family-reasoning",
                             "compaction": "orchestrator",
                             "auxiliaries": "orchestrator"}

    def test_v3_explicitly_allows_colocation(self):
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "version": 3,
            "orchestrator": {"recipe": "o.yaml"},
            "families": [{"name": "c", "models": ["m.yaml"],
                          "allow_colocation": True}]})
        assert t.families[0].allow_colocation is True

    def test_v3_omissions_are_absent_not_empty(self):
        """A v3 template omitting the keys parses with them ABSENT (None), NOT
        defaulted to empty lists — absence must be distinguishable from empty,
        because omission means do-not-touch later."""
        t = ti.ClusterTemplate.from_dict({"name": "x", "version": 3,
                                          "orchestrator": "o.yaml"})
        assert t.orchestrator.nodes is None          # absent, not []
        assert t.routing is None                     # absent, not {}
        # and with a family present, both family keys are absent (None/False)
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "version": 3, "orchestrator": "o.yaml",
            "families": [{"name": "c", "models": ["m.yaml"]}]})
        assert t.families[0].nodes is None           # absent, not []
        assert t.families[0].allow_colocation is False  # default false

    def test_absent_nodes_distinguishable_from_empty_list(self):
        """None (omitted) and [] (explicitly empty) must round-trip differently."""
        omitted = ti.ClusterTemplate.from_dict(
            {"name": "x", "version": 3, "orchestrator": {"recipe": "o.yaml"}})
        empty = ti.ClusterTemplate.from_dict(
            {"name": "x", "version": 3,
             "orchestrator": {"recipe": "o.yaml", "nodes": []}})
        assert omitted.orchestrator.nodes is None
        assert empty.orchestrator.nodes == []
        assert omitted.orchestrator.to_dict() != empty.orchestrator.to_dict()
        # omitted serializes WITHOUT the key; empty serializes WITH "nodes": []
        assert "nodes" not in omitted.orchestrator.to_dict()
        assert empty.orchestrator.to_dict()["nodes"] == []

    def test_roundtrip_stable(self):
        """from_dict(to_dict(x)) == x — the model is self-consistent."""
        a = ti.ClusterTemplate.from_dict(V3_FULL)
        b = ti.ClusterTemplate.from_dict(a.to_dict())
        assert a.to_dict() == b.to_dict()
        assert b.orchestrator.nodes == a.orchestrator.nodes
        assert b.families[0].nodes == a.families[0].nodes
        assert b.routing == a.routing

    def test_v2_still_rejects_new_keys(self):
        """v3 keys on a v1/v2 template are still topology pins → refused loudly
        (an operator must bump version: 3 to use them, not silently drop them)."""
        with pytest.raises(ti.TemplateIntentError) as e:
            ti.ClusterTemplate.from_dict({
                "name": "x", "version": 2, "orchestrator": "o.yaml",
                "families": [{"name": "c", "models": ["m.yaml"],
                              "nodes": ["192.0.2.246"]}]})
        assert "nodes" in str(e.value)

        with pytest.raises(ti.TemplateIntentError) as e:
            ti.ClusterTemplate.from_dict({
                "name": "x", "version": 2, "orchestrator": "o.yaml",
                "routing": {"delegation": "orchestrator"}})
        assert "routing" in str(e.value)

    def test_v3_does_not_reject_nodes_keys(self):
        """version: 3 must NOT be refused for having nodes/routing (they're valid)."""
        t = ti.ClusterTemplate.from_dict(V3_FULL)
        assert t.version == 3 and t.routing

    def test_v3_legacy_topology_keys_still_rejected(self):
        """v3 does not resurrect pre-v2 topology pins."""
        with pytest.raises(ti.TemplateIntentError) as e:
            ti.ClusterTemplate.from_dict({
                "name": "x", "version": 3, "orchestrator": "o.yaml",
                "orchestrator_node": "192.0.2.244"})
        assert "orchestrator_node" in str(e.value)
        with pytest.raises(ti.TemplateIntentError) as e:
            ti.ClusterTemplate.from_dict({
                "name": "x", "version": 3, "orchestrator": "o.yaml",
                "families": [{"name": "c", "models": ["m.yaml"],
                              "proxy": {"port": 4001}}]})
        assert "proxy.port" in str(e.value)


# ── schema v3 byte-identical regression (every shipped v2 template) ─────────

def test_v2_templates_parse_byte_identical_to_golden():
    """Every existing v2 template in templates/ must parse to BYTE-IDENTICAL
    output as before the v3 additions. Guarded against a stored golden snapshot
    captured from the pre-v3 code: if v3 parsing changed ANYTHING about how a
    v2 template parses (dropped a field, added a spurious one, reordered), this
    fails. This is the regression guard that makes any honest breakage loud."""
    import glob, json, os, yaml
    here = os.path.dirname(os.path.abspath(__file__))
    golden_path = os.path.join(here, "_v2_parsed_golden.json")
    assert os.path.exists(golden_path), "missing golden snapshot"
    with open(golden_path) as fh:
        golden = json.load(fh)
    assert golden, "empty golden snapshot"

    templates = sorted(glob.glob(
        os.path.join(os.path.dirname(here), "templates", "**", "*.yaml"),
        recursive=True))
    parsed = {}
    for f in templates:
        with open(f) as fh:
            data = yaml.safe_load(fh) or {}
        name = data.get("name")
        if not name:
            continue
        parsed[name] = ti.ClusterTemplate.from_dict(data).to_dict()

    # The guard is that every template IN the golden snapshot still parses
    # byte-identically — NOT that the template directory is frozen. Adding a
    # template is a normal change and must not fail this test; REMOVING or
    # RENAMING one still does, which is the regression that matters.
    assert set(golden) <= set(parsed), \
        f"template(s) in golden snapshot disappeared or were renamed: " \
        f"missing={set(golden)-set(parsed)}"
    for name in golden:
        assert parsed[name] == golden[name], \
            f"template '{name}' parsed output differs from pre-v3 golden"


# ── schema v3: explicit NODES → placement (T2, t_083b6cf8) ──────────────────
# When a unit declares `nodes:`, resolve() uses that list VERBATIM and BYPASSES
# the resolver's placement inference. nodes[0] is the span PRIMARY (exposes the
# endpoint); the rest are tp peers — the same convention as
# cmdlib.serving_unit_scoreboard(), so /cluster, self-heal and ops.pick_node
# stay consistent with the template.
#
# The critical assertion: explicit placement must resolve to exactly the named
# spans in BOTH states — with the target nodes RUNNING (reserved) and with them
# FREE. The resolver historically got the free case wrong (t_16dcceb4), so
# proving only one state would prove nothing. Bypassing the resolver means the
# result is identical regardless of node state.

class TestExplicitPlacement:
    """T2: `nodes:` on a unit is used verbatim, bypassing resolver inference."""

    def _explicit_template(self, *, orch_nodes=None, fam_nodes=None, fam_tp=2):
        orch = {"recipe": "o.yaml"}
        if orch_nodes is not None:
            orch["nodes"] = orch_nodes
            orch["tp"] = len(orch_nodes)
        fam = {"name": "reasoning",
               "models": [{"recipe": "big.yaml", "tp": fam_tp}]}
        if fam_nodes is not None:
            fam["nodes"] = fam_nodes
        return ti.ClusterTemplate.from_dict({
            "name": "x", "version": 3, "orchestrator": orch, "families": [fam]})

    def _topo4(self):
        # 4-node cluster: gateway .1 + workers .2/.3/.4 (like 4node-dual-dsv4)
        return FakeTopo(orchestrator=FakeNode("192.0.2.1"),
                        workers=[FakeNode(f"192.0.2.{2+i}") for i in range(3)])

    def _running_reasoning(self, nodes):
        # Running-family reserved bookkeeping — mirrors serving.json.
        return {ip: {"kind": "worker", "family": "reasoning", "model": "big"}
                for ip in nodes}

    # NOTE on discriminating power: these tests deliberately use explicit spans
    # that the BROKEN resolver would NOT produce. With a tp=2 family on workers
    # .2/.3/.4, inference independently chooses [.2,.3] before any spanning.
    # By naming [.3,.4] explicitly we make the bypass observable: if the
    # explicit branch were disabled, resolve() would fall back to inference and
    # emit [.2,.3] (or, in the reserved/free states, whatever inference yields)
    # — NOT [.3,.4]. So disabling the feature makes these fail loudly instead
    # of coincidentally passing. This is the honesty the task demands: testing
    # a span that happens to equal the inferred one proves nothing.

    EXPLICIT_FAM = ["192.0.2.3", "192.0.2.4"]   # != inferrable [.2,.3]

    def test_explicit_family_nodes_source_family_targets_running(self):
        """Explicit nodes with the targets RUNNING (reserved) → exactly those spans.
        The named span is one inference would NOT produce, so a resolver fallback
        cannot sneak past this assertion."""
        t = self._explicit_template(fam_nodes=self.EXPLICIT_FAM)
        plan = ti.resolve(t, self._topo4(), _coster=_coster(),
                          reserved={"192.0.2.1": {"kind": "orchestrator", "family": None,
                                                 "model": "o"},
                                    **self._running_reasoning(self.EXPLICIT_FAM)})
        units = plan.families[0].units
        assert len(units) == 1
        assert units[0].nodes == self.EXPLICIT_FAM
        assert units[0].tp == 2

    def test_explicit_family_nodes_identical_when_targets_free(self):
        """Explicit nodes with the targets FREE → exactly those spans (identical
        to the running case). This is the case the resolver historically got
        wrong (pool=[] on free nodes); explicit placement must not depend on it.
        Red-green guard: the free path bypasses the resolver entirely, so FREE
        and RUNNING give the same answer — and it's NOT the inferred one."""
        t = self._explicit_template(fam_nodes=self.EXPLICIT_FAM)
        plan = ti.resolve(t, self._topo4(), _coster=_coster())   # no reserved
        units = plan.families[0].units
        assert len(units) == 1
        assert units[0].nodes == self.EXPLICIT_FAM
        assert units[0].tp == 2

    def test_explicit_nodes0_is_primary_rest_are_tp_peers(self):
        """nodes[0] is the span primary (exposes the endpoint); the rest are tp
        peers — matching serving_unit_scoreboard, which reads the span with
        index 0 as primary. The span order must survive into serving.json so
        /cluster and self-heal classify the same way."""
        t = self._explicit_template(fam_nodes=self.EXPLICIT_FAM)
        plan = ti.resolve(t, self._topo4(), _coster=_coster())
        unit = plan.families[0].units[0]
        # primary is FIRST in the ordered span; everything after is a tp peer
        assert unit.nodes == self.EXPLICIT_FAM
        assert unit.nodes[0] == "192.0.2.3"
        assert unit.nodes[1:] == ["192.0.2.4"]
        # serving.json keeps the same order: scoreboard reads nodes[0] as primary
        js = ti.to_serving_json(plan)
        worker = [u for u in js["units"] if u["role"] == "worker"][0]
        assert worker["nodes"] == self.EXPLICIT_FAM
        assert worker["tp"] == 2

    def test_explicit_orchestrator_nodes_verbatim(self):
        """Orchestrator explicit nodes bypass the resolver and claim the whole
        span (peers never handed to an inferred family)."""
        t = self._explicit_template(orch_nodes=["192.0.2.1", "192.0.2.4"],
                                    fam_nodes=None)   # family stays inferred
        plan = ti.resolve(t, self._topo4(), _coster=_coster())
        assert plan.orchestrator.nodes == ["192.0.2.1", "192.0.2.4"]
        assert plan.orchestrator.tp == 2
        # the orchestrator's peer .4 must not leak into the inferred family
        fam_nodes = {n for u in plan.families[0].units for n in u.nodes}
        assert "192.0.2.4" not in fam_nodes
        assert "192.0.2.1" not in fam_nodes
        # family resolves to the two remaining free workers .2 .3
        assert fam_nodes == {"192.0.2.2", "192.0.2.3"}

    def test_explicit_nodes_both_units_disjoint_spans(self):
        """The canonical 4node-dual-dsv4 layout: orchestrator [.1,.4] and family
        [.2,.3] land on exactly their named spans, each primary-first."""
        t = ti.ClusterTemplate.from_dict({
            "name": "4node-dual-dsv4", "version": 3,
            "orchestrator": {"recipe": "o.yaml", "tp": 2,
                             "nodes": ["192.0.2.1", "192.0.2.4"]},
            "families": [{"name": "reasoning",
                          "models": [{"recipe": "big.yaml", "tp": 2}],
                          "nodes": ["192.0.2.2", "192.0.2.3"]}]})
        plan = ti.resolve(t, self._topo4(), _coster=_coster())
        assert plan.orchestrator.nodes == ["192.0.2.1", "192.0.2.4"]
        assert plan.families[0].units[0].nodes == ["192.0.2.2", "192.0.2.3"]

    def test_explicit_family_node_count_mismatch_tp_raises(self):
        """An explicit span whose length != model tp is an impossible placement —
        resolve() refuses it rather than emitting an incoherent unit."""
        t = self._explicit_template(fam_nodes=["192.0.2.2", "192.0.2.3"],
                                    fam_tp=3)
        with pytest.raises(ti.TemplateIntentError) as e:
            ti.resolve(t, self._topo4(), _coster=_coster())
        assert "2 nodes listed but model tp=3" in str(e.value)

    def test_explicit_orchestrator_node_count_mismatch_tp_raises(self):
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "version": 3,
            "orchestrator": {"recipe": "o.yaml", "tp": 2,
                             "nodes": ["192.0.2.1"]}})   # 1 node but tp=2
        with pytest.raises(ti.TemplateIntentError) as e:
            ti.resolve(t, self._topo4(), _coster=_coster())
        assert "1 nodes listed but tp=2" in str(e.value)

    def test_explicit_family_omitting_nodes_resolves_exactly_as_today(self):
        """A v3 template that OMITS nodes on the family must resolve EXACTLY as
        today's inferred resolver — explicit placement must not perturb the
        omission path. Compare against the hand-computed inferred result."""
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "version": 3, "orchestrator": "o.yaml",
            "families": [{"name": "reasoning",
                          "models": [{"recipe": "big.yaml", "tp": 1}],
                          "workers": "remaining"}]})
        plan = ti.resolve(t, self._topo4(), _coster=_coster())
        # inferred: one tp=1 unit per worker node, all three workers (.2 .3 .4)
        units = plan.families[0].units
        assert len(units) == 3
        assert sorted(u.nodes[0] for u in units) == ["192.0.2.2", "192.0.2.3", "192.0.2.4"]
        assert all([len(u.nodes) == 1 and u.tp == 1] for u in units)

    def test_explicit_nodes_mixed_with_inferred_siblings(self):
        """One family with explicit nodes and a later family without: the explicit
        span is claimed, so the inferred sibling can only use what remains."""
        t = ti.ClusterTemplate.from_dict({
            "name": "x", "version": 3, "orchestrator": "o.yaml",
            "families": [
                {"name": "reasoning",
                 "models": [{"recipe": "big.yaml", "tp": 2}],
                 "nodes": ["192.0.2.3", "192.0.2.4"]},
                {"name": "vision", "models": [{"recipe": "v.yaml", "tp": 1}],
                 "workers": "all"},
            ]})
        plan = ti.resolve(t, self._topo4(), _coster=_coster())
        reasoning, vision = plan.families
        assert reasoning.units[0].nodes == ["192.0.2.3", "192.0.2.4"]
        # explicit reasoning claimed .3/.4; vision can only reach the free .2
        assert {u.node for u in vision.units} == {"192.0.2.2"}

    def test_explicit_tp1_family_on_single_node(self):
        """A tp=1 model on a one-node explicit span resolves to that exact node,
        primary (index 0) — len(nodes)==tp==1 is valid. Uses a node inference
        would NOT lead with (.3), so a resolver fallback cannot pass it."""
        t = self._explicit_template(fam_nodes=["192.0.2.3"], fam_tp=1)
        plan = ti.resolve(t, self._topo4(), _coster=_coster())
        assert len(plan.families[0].units) == 1     # exactly ONE unit, not 3
        unit = plan.families[0].units[0]
        assert unit.nodes == ["192.0.2.3"]
        assert unit.tp == 1
