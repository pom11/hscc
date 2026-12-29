"""Topology-free cluster templates (D16/D17) — intent in, resolved plan out.

A template describes INTENT only: which recipes, what family structure, how many
workers. It carries NO IPs and NO ports. At apply time `resolve()` maps it onto
the live cluster (from discovery) and assigns ports + nodes via sparkrun-cost
auto-fit (recipe_cost.plan_placement). This dissolves the topology leak at the
root and makes re-IP / add-node need zero template edits.

Schema v2:
  ModelIntent   {recipe, tp, pp}
  FamilyIntent  {name, models[], workers: "all"|N|"remaining", proxy: bool}
  ClusterTemplate {name, version, description, orchestrator: ModelIntent, families[]}

Schema v3 (all new keys optional; v2 templates parse byte-identically):
  ModelIntent   adds nodes: [ip,...] | None        (explicit span; nodes[0]=primary)
  FamilyIntent  adds nodes: [ip,...] | None, allow_colocation: bool=False
  ClusterTemplate adds routing: {consumer: unit_name} | None

The new keys default to None/False so that a template which OMITS them parses
with them absent (None) — deliberately distinguishable from an empty list `[]`,
because omission means "do not touch" at apply time. `to_dict()` omits any key
that is None / default-False, so a v2 template round-trips to byte-identical
output before and after the v3 additions.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import List, Optional, Union, Any, Dict, Iterable

try:
    from . import recipe_cost as _rc
except ImportError:
    import recipe_cost as _rc


class TemplateIntentError(ValueError):
    """Invalid intent template (bad shape) or unresolvable against the cluster."""


# The v4-only declaration blocks (docs/design/2026-10-15-template-declarations.md
# §1.6). Listed ONCE here so the legacy-key refusal below and any future
# consumer agree on exactly which keys arrived with version 4.
_V4_DECLARATION_KEYS = ("endpoints", "proxy", "caps", "reasoning")


def _deep_copy(value: Any) -> Any:
    """Copy a declaration block out of the parsed template.

    ``to_dict()`` hands the caller a value it may mutate (a preview render, a
    JSON dump, a test fixture). A nested dict/list parsed straight out of the
    source YAML must never be shared, or a caller editing the "copy" edits the
    template object and the next render silently differs.
    """
    if isinstance(value, dict):
        return {k: _deep_copy(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_deep_copy(v) for v in value]
    return value


# ── Intent schema (what the user authors) ───────────────────────────────────

@dataclass
class ModelIntent:
    recipe: str
    tp: int = 1
    pp: int = 1
    # v3: explicit node span. None = not specified (resolver infers as before);
    # []  = explicitly empty (distinguishable from None); [ip,...] = used verbatim.
    # nodes[0] is the span primary (exposes the endpoint); the rest are tp peers
    # — consistent with serving_unit_scoreboard() and ops.pick_node.
    nodes: Optional[List[str]] = None
    # v3: per-unit GPU memory fraction, passed to sparkrun as --gpu-mem.
    # None = not specified → the recipe's own default wins (previous behaviour).
    #
    # This exists for CO-LOCATION. Two units sharing a node each inherit their
    # recipe's own gpu_memory_utilization, and those are written assuming the
    # unit owns the GPU — so two recipes at 0.8 ask for 160% of one card and the
    # second fails to start. VRAM-sum checks do not catch it, because the sum of
    # the WEIGHTS fits; it is the reservation fraction that does not.
    gpu_memory_utilization: Optional[float] = None
    # v4 (PR #106 precedent — a model-level key, no schema-version bump):
    # per-unit vLLM concurrency cap, passed to sparkrun as `-o max_num_seqs=N`
    # (sparkrun's repeatable `-o key=value` override — there is no dedicated
    # flag). None = not specified → the recipe's own default wins.
    #
    # This exists for THROUGHPUT SHAPING. Recipes write their own
    # max_num_seqs assuming the unit is the only thing that matters (the
    # flash-next solo recipe ships 8); the operator rule for this fleet is
    # <=5 running requests per node, and several recipes pin 1. A template
    # could state neither until this key existed — `sparkrun run` accepts the
    # override, but ModelIntent had no field to carry it.
    max_num_seqs: Optional[int] = None
    # media M4 (docs/design/media-serving.md §4): what this unit SERVES.
    # "chat" (default) = an LLM unit — the whole pre-media fleet. "image" /
    # "video" = a media unit (an SGLang-Diffusion server; recipe lives under
    # recipes/media/, M1). Model-level key, no schema-version bump (the #106
    # max_num_seqs precedent), and — like every addition since v2 — omit-on-
    # default in to_dict() so every pre-media template round-trips byte-identically.
    #
    # `chat` is spelled out (rather than None) because "is this a media unit" is
    # a question three consumers ask (placement §5, proxy registration §3, the
    # M5/M6 client packs) — an explicit default beats absence-checking at every
    # call site. kind NEVER enters the serve argv (§4: drift compare stays
    # zero-impact by construction); it is carried for the consumers above.
    kind: str = "chat"

    @staticmethod
    def from_dict(d: Union[str, dict]) -> "ModelIntent":
        if isinstance(d, str):
            return ModelIntent(recipe=d)
        if not isinstance(d, dict) or not d.get("recipe"):
            raise TemplateIntentError(f"model needs a recipe: {d!r}")
        return ModelIntent(
            recipe=d["recipe"], tp=int(d.get("tp", 1)),
            pp=int(d.get("pp", 1)),
            nodes=_nodes_from(d),
            gpu_memory_utilization=_gpu_mem_from(d),
            max_num_seqs=_max_num_seqs_from(d),
            kind=_kind_from(d))

    def to_dict(self) -> dict:
        """Canonical round-trip form. Omits default/absent v3 keys so a v2
        template reproduces its pre-v3 dict exactly (byte-identical)."""
        out: dict = {"recipe": self.recipe}
        if self.tp != 1:
            out["tp"] = self.tp
        if self.pp != 1:
            out["pp"] = self.pp
        if self.nodes is not None:
            out["nodes"] = list(self.nodes)
        if self.gpu_memory_utilization is not None:
            out["gpu_memory_utilization"] = self.gpu_memory_utilization
        if self.max_num_seqs is not None:
            out["max_num_seqs"] = self.max_num_seqs
        # media M4: emitted only when non-chat (the uniform_pool/serve_cmd
        # omit-if-default convention) — a pre-media template's dict is untouched
        # by this line, which is what tests/_v2_parsed_golden.json pins.
        if self.kind != "chat":
            out["kind"] = self.kind
        return out


def _max_num_seqs_from(d: dict) -> Optional[int]:
    """Extract ``max_num_seqs``. Absent → None (the recipe's own default wins).

    Validated here rather than at apply: a non-integer, a bool, or a value
    below 1 is always a template bug (vLLM rejects all three at startup), and
    catching it in parsing means `validate` reports it offline instead of the
    fleet refusing mid-provision. Mirrors :func:`_gpu_mem_from`.
    """
    raw = d.get("max_num_seqs")
    if raw is None:
        return None
    # bools are ints in Python but never a sequence count — reject explicitly.
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise TemplateIntentError(
            f"max_num_seqs must be an integer >= 1, got {raw!r}")
    if raw < 1:
        raise TemplateIntentError(
            f"max_num_seqs must be >= 1, got {raw}")
    return raw


def _gpu_mem_from(d: dict) -> Optional[float]:
    """Extract ``gpu_memory_utilization``. Absent → None (recipe default wins).

    Validated here rather than at apply: a fraction outside (0, 1] is always a
    template bug, and catching it in parsing means `validate` reports it offline
    instead of the fleet refusing mid-provision.
    """
    raw = d.get("gpu_memory_utilization")
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        raise TemplateIntentError(
            f"gpu_memory_utilization must be a number, got {raw!r}")
    if not (0.0 < val <= 1.0):
        raise TemplateIntentError(
            f"gpu_memory_utilization must be in (0, 1], got {val}")
    return val


def _nodes_from(d: dict) -> Optional[List[str]]:
    """Extract ``nodes`` from a v3 dict. Absent → None; ``[]`` → [] ; list → list.
    Absence is preserved as None so "do not touch" is distinguishable from an
    explicitly-empty list."""
    raw = d.get("nodes")
    if raw is None:
        return None
    return [str(x) for x in raw]


# media M4 (docs/design/media-serving.md §4): the ONLY legal ``kind`` values.
# chat = LLM unit (the whole pre-media fleet); image / video = media units
# (SGLang-Diffusion servers, recipes/media/ — M1). The kind→LiteLLM-mode
# mapping (image→image_generation etc.) is owned by media_registration, NOT
# here: this module only answers "what vocabulary is legal in the template".
UNIT_KINDS = ("chat", "image", "video")


def _kind_from(d: dict) -> str:
    """Extract ``kind``. Absent → "chat" (every pre-media unit is a chat unit).

    Validated at parse like :func:`_max_num_seqs_from` / :func:`_gpu_mem_from`:
    a value outside UNIT_KINDS is always a template bug (a typo'd kind would
    silently register a diffusion server as a chat backend — §3 fail-closed
    doctrine), so ``hscc template validate`` reports it offline instead of the
    fleet serving nonsense. Case-sensitive on purpose: the vocabulary is exact.
    """
    raw = d.get("kind")
    if raw is None:
        return "chat"
    if not isinstance(raw, str) or raw not in UNIT_KINDS:
        raise TemplateIntentError(
            f"kind must be one of {'|'.join(UNIT_KINDS)}, got {raw!r}")
    return raw


@dataclass
class FamilyIntent:
    name: str
    models: List[ModelIntent]
    workers: Union[str, int] = "all"   # "all" | N | "remaining"
    proxy: bool = True
    # v3: explicit node span (used verbatim when present); None = not specified.
    nodes: Optional[List[str]] = None
    # v3: default false. When two units name the same node, apply blocks unless
    # BOTH set allow_colocation: true. (Carried; application is a later card.)
    allow_colocation: bool = False

    @staticmethod
    def from_dict(d: dict) -> "FamilyIntent":
        if not isinstance(d, dict) or not d.get("name"):
            raise TemplateIntentError(f"family needs a name: {d!r}")
        models = [ModelIntent.from_dict(m) for m in (d.get("models") or [])]
        if not models:
            raise TemplateIntentError(f"family '{d['name']}' has no models")
        workers = d.get("workers", "all")
        if isinstance(workers, str) and workers not in ("all", "remaining"):
            raise TemplateIntentError(
                f"family '{d['name']}' workers must be 'all', 'remaining', or an int")
        return FamilyIntent(name=d["name"], models=models, workers=workers,
                            proxy=bool(d.get("proxy", True)),
                            nodes=_nodes_from(d),
                            allow_colocation=bool(d.get("allow_colocation", False)))

    def to_dict(self) -> dict:
        """Canonical round-trip form. Omits default/absent v3 keys so a v2
        family reproduces its pre-v3 dict exactly (byte-identical)."""
        out: dict = {"name": self.name}
        if self.models:
            out["models"] = [m.to_dict() for m in self.models]
        if self.workers != "all":
            out["workers"] = self.workers
        if self.proxy is not True:
            out["proxy"] = self.proxy
        if self.nodes is not None:
            out["nodes"] = list(self.nodes)
        if self.allow_colocation:
            out["allow_colocation"] = True
        return out


@dataclass
class ClusterTemplate:
    name: str
    orchestrator: ModelIntent
    families: List[FamilyIntent] = field(default_factory=list)
    version: int = 2
    description: str = ""
    # v3: consumer -> unit name (e.g. {"delegation": "family-reasoning"}).
    # None = whole block absent = "do not touch" any routing config at apply.
    routing: Optional[Dict[str, str]] = None
    # v3: treat N identical replicas as ONE role-agnostic pool.
    #
    # HSCC's shape is orchestrator + families, and a unit's alias follows that
    # role (`orchestrator-model` vs `worker-model`). When every unit runs the
    # SAME recipe that split is meaningless: any node can do any work. With
    # uniform_pool:
    #   * every unit gets a DISTINCT port, and
    #   * every unit advertises BOTH aliases,
    # so `orchestrator-model` and `worker-model` each load-balance across all
    # N units and no request cares which node is nominally the orchestrator.
    #
    # Default False: omission preserves the role-split behaviour exactly.
    uniform_pool: bool = False

    # ── v4 declarations (docs/design/2026-10-15-template-declarations.md) ──
    #
    # All three are OPTIONAL and default None = whole block absent. They are
    # carried as parsed-verbatim structure (the spec's "generic pass-through"
    # posture for ``proxy:``), NOT flattened into typed fields: what they MEAN
    # at apply time is C2's contract (§4), and what is legal in them is the
    # structural validator's (§5). Parsing here only guarantees shape — the
    # semantic rejections live in cluster_template._structural_validate.
    #
    # endpoints: {mode, chat, delegation, profiles: {selector: target}} — the
    #   declaration of where hermes talks (§1). Targets are symbolic only.
    # proxy: {families: {<name>: {routing, max_parallel_requests, ...}}} —
    #   balancer + per-deployment knobs (§2). Several knobs are INERT (§8);
    #   carrying them is recording them, never promising they work.
    # caps: {max_in_progress, max_in_progress_per_profile,
    #        expected_requests_per_card} — kanban concurrency (§3).
    # reasoning: {max, standard, light} — this model's reasoning-effort string
    #   per abstract tier (orchestrators+reviewers / workers / subagents). The
    #   value is model vocabulary, which is why the template, not the role
    #   spec, owns it.
    #
    # Byte-identity note: v4 keys are REFUSED below for version < 4, so a v3
    # template can never reach to_dict() with any of these set. to_dict()
    # therefore emits them only when non-None — a v2/v3 template still
    # round-trips byte-identically (the same pattern `routing`/`uniform_pool`
    # use, and pinned by the golden snapshots).
    endpoints: Optional[Dict[str, Any]] = None
    proxy: Optional[Dict[str, Any]] = None
    caps: Optional[Dict[str, Any]] = None
    reasoning: Optional[Dict[str, Any]] = None

    @staticmethod
    def from_dict(d: dict) -> "ClusterTemplate":
        if not isinstance(d, dict) or not d.get("name"):
            raise TemplateIntentError("template needs a name")
        orch = d.get("orchestrator")
        if not orch:
            raise TemplateIntentError("template needs an orchestrator")
        version = int(d.get("version", 2))
        # Reject legacy topology keys so an old template fails loudly, not silently.
        legacy = [k for k in ("orchestrator_node", "cluster_size") if k in d]
        for fam in (d.get("families") or []):
            if isinstance(fam, dict) and isinstance(fam.get("proxy"), dict):
                legacy.append(f"families.{fam.get('name','?')}.proxy.port")
        # The v3-only keys are still topology pins on v1/v2 templates: refuse so
        # an operator doesn't silently have them dropped. v3 parses them instead.
        if version < 3:
            if "routing" in d:
                legacy.append("routing")
            if "uniform_pool" in d:
                legacy.append("uniform_pool")
            for fam in (d.get("families") or []):
                if isinstance(fam, dict) and "nodes" in fam:
                    legacy.append(f"families.{fam.get('name','?')}.nodes")
            if isinstance(orch, dict) and "nodes" in orch:
                legacy.append("orchestrator.nodes")
        # The v4 declaration blocks are refused below v4 for the same reason
        # §1.6 asks for: they are not topology pins, but they are keys this
        # engine version cannot honour, and silently dropping them would let a
        # template claim routing/balancer/caps intent the apply path never
        # reads. v4 parses them instead.
        if version < 4:
            for k in _V4_DECLARATION_KEYS:
                if k in d:
                    legacy.append(k)
        if legacy:
            raise TemplateIntentError(
                "v2 templates are topology-free — remove pinned keys: "
                + ", ".join(legacy))
        routing = None
        raw_routing = d.get("routing")
        if raw_routing is not None:
            routing = {str(k): str(v) for k, v in raw_routing.items()}
        return ClusterTemplate(
            name=d["name"],
            orchestrator=ModelIntent.from_dict(orch),
            families=[FamilyIntent.from_dict(f) for f in (d.get("families") or [])],
            version=version,
            description=d.get("description", ""),
            routing=routing,
            uniform_pool=bool(d.get("uniform_pool", False)),
            # Parsed verbatim (dict/list/scalar as authored) — see the field
            # docs. A non-mapping here is deliberately NOT raised at parse time:
            # §5 wants the structural layer's own words for it ("proxy: expected
            # a mapping (generic pass-through dict), got list"), which needs the
            # raw value. The same pattern that lets unknown-key detection see
            # keys parsing discarded.
            endpoints=d.get("endpoints"),
            proxy=d.get("proxy"),
            caps=d.get("caps"),
            reasoning=d.get("reasoning"),
        )

    def to_dict(self) -> dict:
        """Canonical round-trip form. Omits default/absent v3 keys so a v2
        template reproduces its pre-v3 dict exactly (byte-identical)."""
        out: dict = {"name": self.name, "version": self.version}
        if self.description:
            out["description"] = self.description
        out["orchestrator"] = self.orchestrator.to_dict()
        if self.families:
            out["families"] = [f.to_dict() for f in self.families]
        if self.routing is not None:
            out["routing"] = dict(self.routing)
        if self.uniform_pool:
            out["uniform_pool"] = True
        # v4 declarations. Reachable only from a version-4 template (parse
        # refuses them below v4), so a v2/v3 template's output is untouched by
        # these lines — the byte-identity the v3 goldens pin.
        if self.endpoints is not None:
            out["endpoints"] = _deep_copy(self.endpoints)
        if self.proxy is not None:
            out["proxy"] = _deep_copy(self.proxy)
        if self.caps is not None:
            out["caps"] = _deep_copy(self.caps)
        if self.reasoning is not None:
            out["reasoning"] = _deep_copy(self.reasoning)
        return out


# ── Resolved plan (concrete nodes + ports, produced at apply) ────────────────

class ResolvedUnit:
    """A resolved deployment unit — may span multiple nodes when tp > 1."""

    def __init__(self, role: str, family: Optional[str], recipe: str,
                 model: str, nodes: List[str], port: int, tp: int, pp: int,
                 gpu_memory_utilization: Optional[float] = None,
                 max_num_seqs: Optional[int] = None,
                 kind: str = "chat"):
        self.role = role
        self.family = family
        self.recipe = recipe
        self.model = model
        self.nodes = nodes        # ordered span; len == tp
        self.port = port
        self.tp = tp
        self.pp = pp
        # None = not specified by the template → recipe default wins.
        self.gpu_memory_utilization = gpu_memory_utilization
        # None = not specified by the template → recipe default wins. The
        # per-unit vLLM concurrency cap, rendered as `-o max_num_seqs=N`.
        self.max_num_seqs = max_num_seqs
        # media M4 (M0 §4): the ModelIntent kind, plumbed through resolve()
        # unchanged. "chat" default = every pre-media unit and every hand-built
        # ResolvedUnit (tests, heal paths) behave exactly as before. Placement
        # rules (§5), proxy registration (§3) and the media client packs read
        # THIS, never a recipe-path guess. Never enters the serve argv.
        self.kind = kind

    @property
    def node(self) -> str:
        """Backward-compat: primary node in the span."""
        return self.nodes[0]

    def __repr__(self) -> str:
        return (f"ResolvedUnit(role={self.role!r}, family={self.family!r}, "
                f"recipe={self.recipe!r}, model={self.model!r}, "
                f"nodes={self.nodes!r}, port={self.port}, tp={self.tp}, pp={self.pp})")


@dataclass
class ResolvedFamily:
    name: str
    # ``base_proxy_port`` when this family routes through the sparkrun gateway,
    # else None. NOT a per-family port: sparkrun keeps ONE gateway per cache dir
    # (its state dir has no port in it and its liveness check is port-agnostic,
    # so a second ``proxy start`` is refused whatever ``--port`` it names), hence
    # every proxy family in a plan resolves to the SAME port — the live gateway's.
    # ``None`` means "no gateway for this family": its consumers fall back to a
    # concrete endpoint. Readers must treat the value as the gateway's address,
    # never as a per-family instance discriminator.
    proxy_port: Optional[int]
    units: List[ResolvedUnit]


@dataclass
class ResolvedPlan:
    template: str
    orchestrator: ResolvedUnit
    families: List[ResolvedFamily]
    # Mirrors ClusterTemplate.uniform_pool so the apply path can see it without
    # re-reading the template.
    uniform_pool: bool = False
    # v4: mirrors ClusterTemplate.endpoints for the same reason — §5's plan-level
    # leg ("every declared endpoint target must resolve to a family that HAS a
    # proxy") needs the declaration alongside the concrete proxy_port, and
    # re-reading the template file from a plan validator would make the check
    # depend on disk state it otherwise never touches.
    #
    # NOT emitted into serving.json (to_serving_json ignores it) — a plan built
    # without it, or a template without the block, keeps serving.json
    # byte-identical.
    endpoints: Optional[Dict[str, Any]] = None

    @property
    def all_units(self) -> List[ResolvedUnit]:
        u = [self.orchestrator]
        for f in self.families:
            u.extend(f.units)
        return u


# ── per-node GPU reservation-fraction cap (docs/design/media-serving.md §5) ──

# §5 rule 1 / §8 Q6 ruling: free co-tenancy is legal and the ONE hard
# placement rule that replaces exclusivity is the per-node sum of declared
# gpu_memory_utilization staying <= 0.8. 0.8 is the operator's bound, not a
# warning threshold (t_eb231482 ruling 2): exceeding it fails resolve(), it
# does not annotate.
PER_NODE_FRACTION_SUM_MAX = 0.8

# 0.25 + 0.55 is 0.8000000000000002 in binary floats; an author who states an
# exactly-0.8 budget (the templates/README co-location example, the
# 4node-colocated-dual 0.4 + 0.4 pair) must not lose to representation noise.
# No authoring value ever sits between +0.8 and +0.8 + 1e-9.
_FRACTION_SUM_EPS = 1e-9


def _fraction_unit_label(unit: "ResolvedUnit") -> str:
    """Unit identity inside fraction-sum errors: family name for a worker,
    role for the orchestrator, plus the served model — enough to find the
    offending row in the template without re-reading every recipe path."""
    return f"{unit.family or unit.role}:{unit.model}"


def check_node_fraction_sums(plan: "ResolvedPlan") -> None:
    """Hard-fail when units sharing a node declare more than 0.8 together.

    Semantics this pins (docs/design/media-serving.md §5, t_e44b9e68):

    * A unit credits its fraction to EVERY node of its span — a tp=2 unit at
      0.70 reserves 0.70 on each of the two cards, matching how ``--gpu-mem``
      reaches the engine per GPU.
    * A unit with NO declared fraction contributes nothing: None means the
      recipe's own default wins, and a number never stated cannot be summed.
      (Templates that rely on recipe defaults keep resolving byte-identically;
      this is the same "declared intent only" posture as every other check in
      resolve().)
    * A unit ALONE on its node is not bound: the rule is about units that
      share a card, and 0.85 to 0.9 for a single model is a normal setting
      that keeps working after an upgrade.
    * Cross-family and cross-role co-tenancy is NOT the problem being caught —
      a node holding image 0.25 + chat 0.55 is legal (§8 Q6). Only the SUM
      over the declared fractions binds.

    The error names the node, the summed total, the cap, and every
    contributing unit (``family:``-prefixed), so an operator can fix the
    template row without a debugger: the whole point of t_e44b9e68 over a
    silent pass.
    """
    per_node: Dict[str, List["ResolvedUnit"]] = {}
    for u in plan.all_units:
        if u.gpu_memory_utilization is None:
            continue
        for node_ip in u.nodes:
            per_node.setdefault(node_ip, []).append(u)
    for node_ip in sorted(per_node):
        contribs = per_node[node_ip]
        if len(contribs) < 2:
            continue
        total = sum(u.gpu_memory_utilization for u in contribs)
        if total > PER_NODE_FRACTION_SUM_MAX + _FRACTION_SUM_EPS:
            detail = ", ".join(
                f"{_fraction_unit_label(u)}={u.gpu_memory_utilization:g}"
                for u in contribs)
            raise TemplateIntentError(
                f"node {node_ip}: gpu_memory_utilization sum {total:.2f} "
                f"exceeds the {PER_NODE_FRACTION_SUM_MAX:g} per-node cap "
                f"(docs/design/media-serving.md §5 rule 1): {detail}")


def _select_workers(spec: Union[str, int], pool: List[str]) -> List[str]:
    """Map workers: all|N|remaining onto the available worker-ip pool."""
    if spec == "all":
        return list(pool)
    if spec == "remaining":
        return list(pool)
    n = int(spec)
    return pool[:n]


def resolve(tpl: ClusterTemplate, topology: Any, *, _coster=None,
            base_proxy_port: int = 4000,
            exclude_nodes: Optional[Iterable[str]] = None,
            reserved: Optional[Dict[str, dict]] = None) -> ResolvedPlan:
    """Map an intent template onto the live cluster topology.

    topology: a discovery.ClusterTopology (orchestrator + workers[, vram_free]).
    Assigns nodes from discovery and ports via recipe_cost.plan_placement.
    exclude_nodes: node IPs that must ALWAYS be dropped from the assignable
    pool, no matter what (hard exclusion). Dropped before any assignment, so
    such a node can never be handed any unit.
    reserved: {node_ip: {"kind": "orchestrator"|"worker", "family": <name|None>,
    "model": <str>}} — nodes that CURRENTLY serve a unit (from serving.json).
    UNIT-AWARE guard: a reserved node may only be assigned to the SAME unit it
    already serves — a worker node may rejoin its own family's span, and an
    orchestrator tp-peer may rejoin the orchestrator span (re-apply
    idempotency). It is NEVER handed to a DIFFERENT unit (the double-provision
    guard: a span member of another family is not silently consumed as a peer
    or solo unit). A node NOT in `reserved` is free and assignable to any unit.
    This replaces the blunt exclude-every-tp-peer approach, which emptied the
    pool on a re-apply of the same template.
    base_proxy_port: the port of the ONE sparkrun gateway. sparkrun keeps one
    gateway per cache dir (not one per port), so EVERY family that declares a
    proxy resolves to this same port — there is no second port to mint, and a
    start on one would only ever be refused. See ResolvedFamily.proxy_port.
    Raises TemplateIntentError when it can't fit / no workers / etc.
    """
    coster = _coster or _rc.recipe_cost
    reserved = reserved or {}
    orch_ip = topology.orchestrator.ip
    orch_model = _model_name(tpl.orchestrator.recipe)
    orch_tp = tpl.orchestrator.tp

    worker_nodes = [{"ip": w.ip, "vram_free_gb": getattr(w, "vram_free_gb", None)}
                    for w in topology.workers]
    # Hard exclusion: drop nodes that must NEVER be assigned, no matter what.
    # This is the explicit caller override; `reserved` (below) is the unit-aware
    # guard that keeps a node out of a DIFFERENT unit without dropping it.
    if exclude_nodes:
        exclude = set(exclude_nodes)
        worker_nodes = [w for w in worker_nodes if w["ip"] not in exclude]
    pool_ips = [w["ip"] for w in worker_nodes]

    def _kind(ip: str) -> Optional[str]:
        return reserved.get(ip, {}).get("kind")

    # ── Orchestrator spanning ─────────────────────────────────────────────
    # v3: explicit nodes BYPASS the resolver — the span is used verbatim.
    # nodes[0] is the span primary (exposes the endpoint); the rest are tp
    # peers, consistent with serving_unit_scoreboard() and ops.pick_node.
    if tpl.orchestrator.nodes is not None:
        orch_span = list(tpl.orchestrator.nodes)
        if len(orch_span) != tpl.orchestrator.tp:
            raise TemplateIntentError(
                f"orchestrator: {len(orch_span)} nodes listed but tp="
                f"{tpl.orchestrator.tp}")
        orch_tp = len(orch_span)          # span length is the authoritative tp
        applied_explicit = True
    else:
        # tp>1: the orchestrator claims its own node + (tp-1) span peers. A node
        # may be a span peer iff it is FREE or already a tp-peer of the
        # orchestrator's own span (re-apply idempotency). A node serving a worker
        # family is never borrowed as an orchestrator peer (double-provision guard).
        orch_span: List[str] = [orch_ip]
        applied_explicit = False
        if orch_tp > 1:
            needed = orch_tp - 1
            candidates = [ip for ip in pool_ips
                          if _kind(ip) in (None, "orchestrator")]
            if len(candidates) < needed:
                raise TemplateIntentError(
                    f"orchestrator tp={orch_tp} but only {len(candidates)} worker "
                    f"nodes available (need {needed} additional nodes)")
            orch_span.extend(candidates[:needed])
            pool_ips = [ip for ip in pool_ips if ip not in orch_span[1:]]

    orchestrator = ResolvedUnit(
        role="orchestrator", family=None, recipe=tpl.orchestrator.recipe,
        model=orch_model, nodes=orch_span, port=8000,
        tp=orch_tp, pp=tpl.orchestrator.pp,
        gpu_memory_utilization=tpl.orchestrator.gpu_memory_utilization,
        max_num_seqs=tpl.orchestrator.max_num_seqs,
        kind=tpl.orchestrator.kind)

    claimed: set = set(orch_span[1:])  # workers claimed by orchestrator span
    if applied_explicit:
        # The whole explicit span is verbatim-occupied, so every member is
        # claimed against later inferred units (the primary is the gateway node,
        # which is never handed to a worker anyway — peers are what matter).
        claimed = set(orch_span)
    resolved_families: List[ResolvedFamily] = []
    # ONE gateway per cluster, so ONE gateway port: `base_proxy_port` is what
    # every proxy family resolves to. This is deliberately NOT a counter — an
    # incremented port here minted a port per proxy family whose start sparkrun
    # could only refuse (one gateway per cache dir), and consumers of the losing
    # family then got a URL on a port nothing ever bound. Both mint sites below
    # (explicit-`nodes:` families and resolved ones) must stay identical.

    for fam in tpl.families:
        # ── v3: explicit family nodes BYPASS the resolver — verbatim span. ──
        # nodes[0] is the span primary (exposes the endpoint); the rest are tp
        # peers — the same convention as serving_unit_scoreboard() and
        # ops.pick_node(), so /cluster and self-heal stay consistent with the
        # template. Every model in the family co-locates across this span.
        if fam.nodes is not None:
            explicit = list(fam.nodes)
            if not explicit:
                raise TemplateIntentError(
                    f"family '{fam.name}': nodes list is empty")
            units: List[ResolvedUnit] = []
            for i, m in enumerate(fam.models):
                if len(explicit) != m.tp:
                    raise TemplateIntentError(
                        f"family '{fam.name}': {len(explicit)} nodes listed "
                        f"but model tp={m.tp}")
                cost = coster(m.recipe)
                if cost.fits is False:
                    raise TemplateIntentError(
                        f"family '{fam.name}': {m.recipe} does not fit a DGX Spark")
                units.append(ResolvedUnit(
                    role="worker", family=fam.name, recipe=m.recipe,
                    model=_model_name(m.recipe), nodes=list(explicit),
                    port=8000 + i, tp=m.tp, pp=m.pp,
                    gpu_memory_utilization=m.gpu_memory_utilization,
                    max_num_seqs=m.max_num_seqs, kind=m.kind))
            for ip in explicit:
                claimed.add(ip)
            resolved_families.append(ResolvedFamily(
                name=fam.name,
                proxy_port=base_proxy_port if fam.proxy else None,
                units=units))
            continue

        # Unit-aware avail: FREE nodes + nodes already serving THIS family
        # (re-apply keeps its own nodes), minus anything already claimed by an
        # earlier unit. A node serving a DIFFERENT family is never handed to
        # this one (double-provision guard) — but it is still a live member of
        # its own unit, so it is NOT subtracted from the family's own pool.
        fam_pool = [ip for ip in pool_ips
                    if ip not in claimed
                    and (_kind(ip) is None
                         or (_kind(ip) == "worker"
                             and reserved[ip].get("family") == fam.name))]
        avail = _select_workers(fam.workers, fam_pool)
        if not avail:
            # MEDIA 08 (t_22fbdbd5): name the blockers. The live 3node-
            # flux2-media check raised "(pool=[], claimed=[])" while both
            # workers sat in serving.json under other families — an empty
            # pool that explains itself only as "the resolver is broken".
            # An OCCUPIED fleet is a different diagnosis than a broken one:
            # every node was there, the double-provision guard dropped it.
            # Workers absent from the cluster entirely keep the exact old
            # message (no blocked= tail) so the two states stay told apart.
            blockers = [f"{ip}->{reserved[ip].get('family') or _kind(ip)}"
                        for ip in pool_ips
                        if _kind(ip) is not None
                        and not (_kind(ip) == "worker"
                                 and reserved[ip].get("family") == fam.name)]
            detail = "".join(f", blocked={b}" for b in blockers)
            raise TemplateIntentError(
                f"family '{fam.name}': no available worker nodes "
                f"(pool={fam_pool}, claimed={sorted(claimed)}{detail})")
        nodes_for_fam = {w["ip"]: w for w in worker_nodes if w["ip"] in avail}

        # Find the max tp in this family
        max_tp = max(m.tp for m in fam.models)

        # A family with multi models cannot have tp>1
        multi = len(fam.models) > 1
        if multi and max_tp > 1:
            raise TemplateIntentError(
                f"family '{fam.name}': cannot co-locate when a model has tp>1 "
                f"(tp>1 needs the node exclusively)")

        # ── Family spanning ───────────────────────────────────────────────
        units: List[ResolvedUnit] = []
        if max_tp > 1:
            # tp>1: each instance consumes `tp` nodes. `workers: N` means N nodes
            # total, so number of instances = N // tp.
            num_instances = len(avail) // max_tp
            if num_instances == 0:
                raise TemplateIntentError(
                    f"family '{fam.name}': tp={max_tp} requires at least {max_tp} "
                    f"nodes but only {len(avail)} available")
            for inst in range(num_instances):
                span = avail[inst * max_tp:(inst + 1) * max_tp]
                for i, m in enumerate(fam.models):
                    cost = coster(m.recipe)
                    if cost.fits is False:
                        raise TemplateIntentError(
                            f"family '{fam.name}': {m.recipe} does not fit a DGX Spark")
                    per = cost.per_gpu_total_gb
                    # VRAM check: every node in the span
                    for node_ip in span:
                        free = nodes_for_fam[node_ip].get("vram_free_gb")
                        if free is not None and per is not None and per > free:
                            raise TemplateIntentError(
                                f"family '{fam.name}': {m.recipe} does not fit node "
                                f"{node_ip} VRAM (need {per} GB > {free} GB free)")
                    units.append(ResolvedUnit(
                        role="worker", family=fam.name, recipe=m.recipe,
                        model=_model_name(m.recipe), nodes=span, port=8000 + i,
                        tp=m.tp, pp=m.pp,
                        gpu_memory_utilization=m.gpu_memory_utilization,
                        max_num_seqs=m.max_num_seqs, kind=m.kind))
                for node_ip in span:
                    claimed.add(node_ip)
        else:
            # tp==1: existing replication behavior — one unit per node
            for ip in avail:
                free = nodes_for_fam[ip].get("vram_free_gb")
                need_sum = 0.0
                for i, m in enumerate(fam.models):
                    cost = coster(m.recipe)
                    if cost.fits is False:
                        raise TemplateIntentError(
                            f"family '{fam.name}': {m.recipe} does not fit a DGX Spark")
                    per = cost.per_gpu_total_gb
                    if per is not None:
                        need_sum += per
                    if free is not None and per is not None and need_sum > free:
                        raise TemplateIntentError(
                            f"family '{fam.name}': models overflow node {ip} VRAM "
                            f"(need {need_sum} GB > {free} GB free)")
                    units.append(ResolvedUnit(
                        role="worker", family=fam.name, recipe=m.recipe,
                        model=_model_name(m.recipe), nodes=[ip], port=8000 + i,
                        tp=m.tp, pp=m.pp,
                        gpu_memory_utilization=m.gpu_memory_utilization,
                        max_num_seqs=m.max_num_seqs, kind=m.kind))
                claimed.add(ip)

        resolved_families.append(ResolvedFamily(
            name=fam.name,
            proxy_port=base_proxy_port if fam.proxy else None,
            units=units))

    plan = ResolvedPlan(template=tpl.name, orchestrator=orchestrator,
                        families=resolved_families,
                        uniform_pool=tpl.uniform_pool,
                        endpoints=getattr(tpl, "endpoints", None))

    # t_e44b9e68: the documented 0.8 per-node fraction-sum bound, enforced.
    # It runs ONLY here — after every placement the fam_pool double-provision
    # guard and the VRAM checks above have already permitted (binding ruling,
    # DECISION-t_eb231482: that guard may never be weakened or reordered; the
    # 'no available worker nodes' failure class must stay the first word on an
    # occupied fleet). media-serving.md §8 Q6: co-tenancy itself stays legal —
    # the fractions, not family exclusivity, are what bound a node.
    check_node_fraction_sums(plan)

    if tpl.uniform_pool:
        # DISTINCT port per unit, assigned here rather than in the three
        # placement branches above (explicit-nodes / tp>1 span / tp==1
        # replication) so they all get it and none can drift.
        #
        # Why it is REQUIRED, not cosmetic: sparkrun's proxy discovery dedupes
        # endpoints by ``(frozenset(actual_models), port)`` with NO host
        # (proxy/discovery.py:_deduplicate_by_identity — it targets one server
        # reachable via both management and ConnectX-7 IPs). N replicas that
        # advertise the same model names on the same port therefore collapse
        # into ONE registered backend, and only the last one ever gets traffic.
        # Observed exactly that: 3 workers on :8000, only one in the proxy.
        #
        # The per-model ``8000 + i`` scheme elsewhere indexes MODELS in a
        # family, so tp=1 replicas of a single model all landed on 8000.
        for n, u in enumerate(plan.all_units):
            u.port = 8000 + n

    return plan


def validate_resolved(plan: ResolvedPlan) -> List[str]:
    """Validate a RESOLVED plan (intent has no ports/nodes to validate). With
    auto-assigned ports, collisions are structurally impossible — this catches
    any residual (node,port) dup + missing recipe."""
    errors: List[str] = []
    seen: set = set()
    for u in plan.all_units:
        # Check EVERY node in the span, not just the primary: a tp>1 unit
        # occupies its whole span, so a second unit landing on any spanned node
        # at the same port is a real conflict. Keying on u.node alone would miss
        # a collision on the 2nd..Nth node.
        for node_ip in u.nodes:
            key = (node_ip, u.port)
            if key in seen:
                errors.append(f"(node,port) collision: {node_ip}:{u.port}")
            seen.add(key)
        if not Path_isfile(u.recipe):
            errors.append(f"{u.role} recipe not found: {u.recipe}")
    return errors


# ── helpers ──────────────────────────────────────────────────────────────────

def Path_isfile(recipe: str) -> bool:
    return os.path.isfile(os.path.expanduser(recipe))


def _model_name(recipe_path: str) -> str:
    """Served model name from a recipe's model: field, else filename stem."""
    expanded = os.path.expanduser(recipe_path)
    if expanded.endswith((".yaml", ".yml")) and os.path.isfile(expanded):
        try:
            import yaml
            with open(expanded) as f:
                cfg = yaml.safe_load(f)
            if isinstance(cfg, dict) and cfg.get("model"):
                return cfg["model"]
        except Exception:
            pass
    return os.path.splitext(os.path.basename(expanded))[0]


def to_serving_json(plan: ResolvedPlan) -> dict:
    """Resolved plan → serving.json (one keepalive unit per worker unit, on its
    assigned port; the orchestrator on 8000).

    ``max_num_seqs`` is carried onto every unit that has one — it MUST be,
    because serving.json is the ONLY record the daemon's wake path reads
    (``hscc_daemon/serving.py:_unit_run_cmd`` builds every ``hscc cluster up`` /
    autodown-wake / gentle-relaunch command from these entries). A cap that was
    applied but not recorded here comes back at the RECIPE default after any
    autodown, reboot or heal cycle — silently breaking a per-node concurrency
    rule the operator stated in the template. Omitted when None (the same
    omit-if-absent rule as ``uniform_pool`` below), so serving.json for a
    template that never mentions the key stays byte-identical.
    """
    units = [{
        "id": "orch",
        "role": "orchestrator",
        "model": plan.orchestrator.model,
        "recipe": plan.orchestrator.recipe,
        "nodes": plan.orchestrator.nodes,
        "port": plan.orchestrator.port,
    }]
    if plan.orchestrator.max_num_seqs is not None:
        units[0]["max_num_seqs"] = plan.orchestrator.max_num_seqs
    # media M4 (M0 §4): kind rides onto the unit record ONLY when non-chat —
    # mirrors the max_num_seqs / uniform_pool omit-if-default rule, so every
    # pre-media template's serving.json stays byte-identical (keepalive,
    # watchdog, engine-wedge read this file; they must see nothing new until
    # someone declares a media unit).
    if getattr(plan.orchestrator, "kind", "chat") != "chat":
        units[0]["kind"] = plan.orchestrator.kind
    for fam in plan.families:
        for u in fam.units:
            short = u.model.split("/")[-1]
            suffix = u.nodes[0].rsplit(".", 1)[-1]
            entry = {
                "id": f"family-{fam.name}-{short}-{suffix}-{u.port}",
                "role": "worker",
                "keepalive": True,
                "model": u.model,
                "recipe": u.recipe,
                "nodes": u.nodes,
                "port": u.port,
                "tp": u.tp,
                "pp": u.pp,
                "family": fam.name,
            }
            if u.max_num_seqs is not None:
                entry["max_num_seqs"] = u.max_num_seqs
            # media M4: non-chat only (see the orchestrator note above). The
            # kind is what proxy registration (§3, media_registration) and the
            # §5 fraction-sum rule read — a unit whose media kind was applied
            # but not recorded here would lose its mode tag after any
            # autodown/wake rebuild of serving.json.
            if getattr(u, "kind", "chat") != "chat":
                entry["kind"] = u.kind
            units.append(entry)
    out = {"version": 2, "units": units}
    # Record the pool shape so downstream consumers that only read serving.json
    # (hscc-roles' profile generator, bootstrap) can tell a role-agnostic pool
    # from a pinned orchestrator WITHOUT re-reading the template. Omitted when
    # false so a non-uniform plan's serving.json stays byte-identical to before.
    if plan.uniform_pool:
        out["uniform_pool"] = True
    return out
