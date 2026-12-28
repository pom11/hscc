# 4-node media layouts: 3 text nodes + 1 media node (media M8)

**Status: PREPARED ONLY.** The two templates below have never been applied, no
unit has been started, no model downloaded. The operator decides if/when to
apply them (card t_4ed233c6 ruling: dry checks only). Every claim here is from
fakes (unit tests) or shipped source; nothing was executed against the fleet.

## The templates

| Template | Text (3 nodes) | Media unit (4th node) | Fraction |
|---|---|---|---|
| `4node/media-video.yaml` (`4node-media-video`) | same recipe as `4node-flash-next-hibrid48` (hibrid48 v5.2 vLLM, `max_num_seqs: 5`), `uniform_pool: true`, ports 8000–8002 | LTX-2.5 FP8 (`kind: video`) | 0.70 |
| `4node/media-image.yaml` (`4node-media-image`) | same as video variant | FLUX.2-klein-9b NVFP4 (`kind: image`) | 0.25 |

One media unit per template, never both on one node: 0.25 + 0.70 = 0.95
exceeds the 0.8 per-node fraction-sum limit (`docs/design/media-serving.md`
§5 rule 1). The fractions are the recipes' own declared tiers.

## Why `3node-flux2-media` fails validate today — ROOT CAUSE

`hscc template validate 3node-flux2-media` fails with
`family 'image': no available worker nodes (pool=[], claimed=[])`.

**Cause: occupied live nodes, NOT a placement defect for `kind: image|video`.**
The chain in `hscc-cluster/template_intent.py::resolve()`:

1. `pool_ips` is built from the topology's FREE workers only
   (`template_intent.py:547`); nodes currently serving a unit arrive via the
   `reserved` map (`resolve()` docstring, `template_intent.py:516-524`).
2. Per family, `fam_pool` keeps a node only if it is unclaimed AND either
   unreserved (`_kind(ip) is None`) or reserved **for this same family**
   (`template_intent.py:644-648`). This is the unit-aware double-provision
   guard: a node serving a DIFFERENT unit is never handed to a new family.
3. Empty `fam_pool` raises at `template_intent.py:651-653` — the observed
   error.

On the live cluster all four workers serve chat units of the running
`4node-flash-next-hibrid48` layout (reserved `kind=worker`, family ≠ `image`),
so the image family's `fam_pool` is empty before `kind` is ever consulted —
placement logic never branches on `kind` for pool math (it only propagates
`m.kind` into `ResolvedUnit.kind`), so there is nothing kind-specific to
break. The fakes pin both sides:
`TestResolveOccupied4thNode` (4th worker still reserved to family `coding` →
same refusal, same message shape) and `TestResolveFree4thNode` (4th worker
free → media unit lands there, ports 8000–8003 distinct) in
`hscc-cluster/tests/test_media_4node_layouts.py`.

## Which running cards suffer, and the caps

Taking one node out of the text pool leaves 3 text workers: ~25% less decode
capacity. The cards that suffer are the ones that saturate the pool — with
the live 6/2 caps (6 total, 2 per node) and 6 cards running on 3 nodes,
per-node sequences push toward the 128k-context KV-pool cliff the hibrid48
recipe header documents (5 × 128k per node is the fit; a 6th sequence on a
node can evict or queue). That is exactly why both templates DECLARE
`kanban.caps: 4/2` — deliberately below the operator SOT of 6/2 — and
applying the template lowers the live caps to match (apply writes
`kanban.*` from the template; see
`hscc-cluster/tests/test_template_declarations.py` GAP-E-3 for why the
template owns caps rather than hand-edits).

> **Corrected by the CAPS LAW (t_598fae61, shipped after this section;
> pinned by `hscc-cluster/tests/test_caps_never_lower.py`; re-verified by
> MEDIA 09 / t_5cb98093):** the sentence above is FALSE on a live fleet.
> An apply never lowers a caps pair the root config already names. The
> lowered 4/2 reaches a live fleet only via `hscc template apply
> <media-template> --confirm --force-caps`, and the restore is the
> pre-switch pair passed as `HSCC_MAX_IN_PROGRESS` /
> `HSCC_MAX_IN_PROGRESS_PER_PROFILE` on the re-apply — NOT a bare re-apply
> (which keeps whatever pair is live). The live SOT pair itself may since
> differ from 6/2 (the caps law finding recorded a live 10/3); the
> authoritative live pair is `caps-last-set.json` / the doctor caps row,
> never this doc. Full protocol:
> `docs/design/media-4node-shape-t_5cb98093.md` §3.

- Lower: `caps <live> → 4/2` — requires `--force-caps` on the apply of
  either 4node-media-* template (without it the live pair is kept).
- Restore: re-apply `4node-flash-next-hibrid48` with the pre-switch pair as
  the two operator envs (law rule 1). No hand-edit in either direction.

## The way there and back (operator procedure — NOT executed)

There (`4node-flash-next-hibrid48` → `4node-media-video|image`):

1. Drain/stop the text unit on the 4th worker (the coding-family unit there),
   so that node leaves `serving.json` reserved state — until it does,
   validate/apply refuses with the root-cause error above (pinned by
   `TestResolveOccupied4thNode`; `TestResolveOccupied4thNode.
   test_free_4th_worker_resolves_after_teardown` shows resolve succeeding
   once the reserved entry is gone).
2. `hscc template apply 4node-media-video` (or `-image`) `--force-caps` —
   the lowered 4/2 writes only with the flag (caps law, note above). Apply
   starts text units on the 3 remaining nodes + the media unit on the 4th.
   Media model weights must already be staged — this card does not cover
   downloads (operator ruling: no live media tests).

Back:

1. Stop the media unit on the 4th node (job-store check first — a running
   video job dies with the unit, media-serving.md §2; MEDIA 09 design §2).
2. Re-apply `4node-flash-next-hibrid48` — the 4th node rejoins the text
   pool. Caps: pass the pre-switch pair as the two operator envs; a bare
   re-apply keeps the live pair (caps law), it does not write 6/2.

## How the proxy lists the media name without breaking the 3 text names

The `:4000` gateway autodiscovers backends by their advertised
`--served-model-name`. Media units advertise NO chat role alias:

- `_unit_serve_names()` returns `""` for any non-chat unit
  (`hscc-cluster/cluster_template.py`, MEDIA EXCEPTION) — the render emits
  the concrete model name only (`ltx-2.5-...` / `flux-2-klein-...`), so a
  diffusion backend never answers `worker-model`/`orchestrator-model`.
- A `family-*` provider for a media family declares its
  `model.default` as the unit's concrete name too
  (`_family_provider_alias()`, media branch).
- The 3 text units are unchanged: identical recipe, each advertising
  `worker-model orchestrator-model` on its own port (8000–8002), exactly as
  under `4node-flash-next-hibrid48`. `uniform_pool` uniformity now binds
  CHAT recipes only (`_structural_validate`): a media recipe can't turn a
  shared chat alias into a routing lottery because a media unit never shares
  a chat alias (media-serving.md §3: one backend per media alias,
  autodiscovery, no fan-out).

Net effect on `GET :4000/v1/models`: the 3 text names resolve as today, and
the media model appears as ONE additional distinct name.

## Verification performed (dry only)

- `hscc-cluster` full test dir green on the branch head (1450 passed /
  3 skipped), including the free-4th-node and occupied-4th-node fakes above.
- No apply, no start, no download was run for this card.
