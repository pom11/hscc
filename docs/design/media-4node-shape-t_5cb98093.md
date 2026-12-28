# 4node-media runtime shape — MEDIA 09 design (card t_5cb98093)

**Status: DESIGN + PREPARED CONFIG ONLY.** No apply, no stop, no start, no
download; nothing on this card touched the fleet. Target release **2.24.0**;
the v2.23.0 gate is met (tagged 2026-12-27, reviewer comment on the card).

Consumes (all on main at design time):
- `hermes-features.md` §2 (fleet-check copy): the shape statement and the
  pre-live checklist this doc makes exact.
- `docs/design/media-serving.md` (M0, operator-approved 2026-10-30) — runtime,
  API contract, LiteLLM registration, §5 VRAM rules, §6 staging, §7 boundary.
- `docs/design/media-4node-layouts.md` + `hscc-cluster/templates/4node/
  media-{video,image}.yaml` (M8, t_4ed233c6) — the two prepared templates and
  the occupied-node root cause. This doc KEEPS both templates' placement,
  ports, aliases, caps values and proxy shape unchanged; it fixes their
  caps-law wording (delta D1 below) and adds the runtime answers M8 deferred.
- **CAPS law (t_598fae61, shipped in the 2.23.0 line)** — `hscc-cluster/tests/
  test_caps_never_lower.py`: a template apply never lowers a caps pair the
  root config already names; `--force-caps` or the two operator envs are the
  only movers. M8's headers predate/miss this and claim apply lowers caps
  automatically — that claim is FALSE on a live fleet and is corrected here.
- `docs/design/media-serving-support-matrix.md` + its MEDIA 09 addendum
  (t_a0d78a25): per-task capability and licence truth for the video units.

Placeholders: `10.0.0.x` = LAN node, `NNN` = port, per the address-guard rule.

---

## 1. Which model loads where, and its share (ruling)

Exactly one media unit runs in the shape, on one node, image **or** video —
never both (0.25 + 0.70 = 0.95 > the 0.8 per-node fraction-sum rule,
media-serving.md §5 rule 1). The two M8 templates ARE the shape; this design
does not add a third.

| Node | Role | Model / server | Advertised name | Share |
|---|---|---|---|---|
| N1 | orchestrator + text | Qwen3.8-Flash-Next-hibrid48, myllmbox vLLM v5.2 recipe, `max_num_seqs: 5` | `orchestrator-model` + `worker-model` (pair, port 8000) | recipe-default (no template `gpu_memory_utilization:` on chat units — engine default owns it, same as today) |
| N2, N3 | text workers | same recipe, `workers: 2`, ports 8001–8002 | same pair, per-port distinct endpoints (uniform_pool) | same as N1 |
| N4 (video variant) | media only | **LTX-2.5-Diffusers, online FP8**, SGLang Diffusion | `ltx-video` only (no chat alias — M8 serve-name rule) | **0.70** (recipe-declared video tier, derived from §5 working set) |
| N4 (image variant) | media only | **FLUX.2-klein-9b NVFP4** (+ BF16 TE/VAE from the base repo), SGLang Diffusion | `flux-klein-gen` only | **0.25** (recipe-declared image tier floor, ~6 GB DiT) |

- Which variant an apply runs is the operator's pick at apply time
  (`4node-media-image` vs `4node-media-video`). Both templates carry the same
  3-node text pool, caps 4/2, `routing: family-coding`, and the no-routing
  media family (one backend per media alias — §3 of M0; a video job's
  poll/content requests must hit the accepting unit).
- **First live run = `4node-media-image`.** Rationale (all design-time):
  synchronous request semantics (no process-local job store to lose, so the
  failover proof in §4 is exercisable end-to-end with a single request);
  0.25 is the smallest claimed tier → most headroom on a unified-memory
  GB10 while the first-boot kernel claims are UNVERIFIED (matrix C2);
  ~45 s-class generation is a fast smoke. The video variant runs second,
  after the image proof passes, and additionally exercises §4's job-loss
  semantics.
- The Wan2.2 recipe (`wan-t2v-sgld.yaml`, 0.70, Apache 2.0) is a
  *recipe-swap* for the video slot later (one template model line + staging),
  not a shape change — no third template now (YAGNI; §8 Q1 ruling keeps it as
  a tier pick, not a schedule).
- GB10 unified memory note (unchanged from M0 §5): a claimed fraction is a
  reservation ceiling, not slack; the remaining 0.30 of N4 is headroom for
  the 0.70 spike during denoise, not capacity for anything else.

## 2. Running sessions on the media node (ruling)

**There is no session to move.** Chat backends are per-request stateless
(vLLM has no server-side session); hermes session state (history, transcripts)
lives client-side, and the proxy fans each request to the least-in-flight
text replica — no card is pinned to N4. "Sessions running on the media node"
are therefore only **in-flight HTTP requests** against that backend at stop
time. Consequences:

- If the text unit on N4 is stopped mid-turn, exactly the requests in flight
  at that instant die (connection reset / 502 through the proxy); the worker
  surfaces a provider error and the card re-runs its next turn normally.
  Nothing is migrated, nothing is corrupted client-side.
- The switch protocol must still **drain, not kill** (fail-closed, before the
  unit is stopped): (a) node N4 must be a plain text worker — never the
  orchestrator node; (b) the coding family keeps 2 healthy workers after the
  stop (reuses the pause-eligibility rule, "leave no healthy unit serving");
  (c) in-flight requests against N4's backend must reach 0, with the proxy
  read as the source — if the proxy's per-deployment in-flight cannot be
  read, the switch refuses (fail closed; no override flag).
- After the switch, cards already running are unaffected: their next request
  lands on N1–N3. The lowered caps (§4 of the M8 templates) keep new work
  from saturating 3 nodes.
- KV-fit arithmetic stays honest: 3 nodes × 5 seq = 15 sequences headroom
  with `max_num_seqs: 5`; 4 running cards at ≤2/node fit under it. This is
  why the pair is 4/2, not just "25 % less capacity" hand-waving.
- **Media-side jobs** are the opposite of chat: video job state is
  process-local and sticky to the accepting unit (M0 §2). Stopping a media
  unit loses its queued/running jobs and their records; clients must
  re-submit. This is the accepted cycle-1 semantics (M0 §3). The return
  command therefore checks the unit's job store (`GET /v1/videos` list) and
  refuses while a job is queued/in_progress — fail closed, no discard flag
  in 2.24.0 (add one only when someone proves the wait is intolerable).

## 3. One command there, one command back (ruling + spec delta)

Today it takes two each way: `resolve()` refuses to place a family on a node
currently reserved to a DIFFERENT family (`template_intent.py` fam_pool
filter + the "no available worker nodes" raise, M8 root cause), and that
guard runs *before* apply's stop-pass can tear anything down. The only
existing stop verbs (`hscc stop <id>`, the node-pause family) do not own the
serving.json reserved-entry removal as one atomic step — the M8 pin test
defines the checkpoint as "serving.json no longer reserves that node".

**Design: a new apply flag — `hscc template apply <name> --confirm
--take-node <node-ip>` (reclaim).** One node per apply, explicit, never
implied. Sequence inside apply, before anything is written:

1. `reserved` (from serving.json) must contain the node, and the node must
   not be the orchestrator's.
2. Quiesce per §2: family keeps a healthy unit after the stop; the node's
   current unit named; proxy in-flight to it reads 0 (refuse on read failure).
3. Stop that unit span (same span-aware stop exec path node-pause uses),
   then remove its unit record from serving.json — the teardown that M8's
   test pins as the precondition.
4. Continue a normal apply (validate → resolve → provision). The freed node
   may host the new family or not; resolve decides as usual.
5. Rollback per the existing snapshot rule (`_snapshot_state`): a failed
   reclaim re-runs the stopped unit before returning.

Caps ride the CAPS law, explicitly (no silent lowering, either direction):

- **There:** `hscc template apply 4node-media-image --confirm --take-node
  <N4> --force-caps` — `--force-caps` is what writes the template's declared
  4/2 over the live pair, and it is loud by the law's own reporting
  (`caps-last-set.json` + per-key source report + doctor row).
- **Back:** `hscc template apply 4node-flash-next-hibrid48 --confirm
  --take-node <N4>` **with the pre-switch pair passed as the operator envs**
  `HSCC_MAX_IN_PROGRESS=<was> HSCC_MAX_IN_PROGRESS_PER_PROFILE=<was>` (law
  rule 1: the operator speaking in this run wins — restore *that pair*,
  read from `caps-last-set.json`/doctor before the "there" apply; do NOT
  `--force-caps` here, which would write the template's start pair 6/2 and
  silently lose any newer live pair such as 10/3).
- The `--take-node` media→text direction also enforces the §2 job-store
  check on the media unit it stops.
- **SHIPPED by t_eaba8f04** (`hscc-cluster/take_node.py`,
  `tests/test_take_node_reclaim.py`): the two commands above are the real CLI,
  guards and all. An apply whose node is NOT named by `--take-node` still
  refuses placement exactly as before — the flag never implies a reclaim.
- Before it shipped the honest statement was: **one-command was NOT
  available; run the M8 two-command procedure** (unit stop + apply), with
  the same quiesce rules §2 states as operator discipline. No flag is
  documented as existing before it is pinned by tests.

Both commands are single-verb once `--take-node` ships; the implementation
card is cut at completion (fanned out by the orchestrator, not built here).

## 4. Failover when the media node is down (ruling)

Text impact is **zero by construction**: all text routing (delegation,
compaction, auxiliaries) is `family-coding`; the media family has no
fallback role, and no chat traffic can reach the media alias. Four failure
classes, distinct visible effects:

| # | Failure | Chat fleet | Media surface | Recovery |
|---|---|---|---|---|
| F1 | media unit process dies, node healthy | unaffected | alias drops from autodiscovery → next `:4000` request gets 400 `Invalid model name`; a video poll to a dead store 404s fast (provider fails fast, no silent re-render) | self-heal relaunches the serving.json unit (generic path); clients re-submit jobs; accepted M0 §3 semantics |
| F2 | node down entirely | unaffected; status reads 3/4 (paused-vs-dead semantics per the cluster-up ruling: a dead node just stays out; no `cluster up` action for it) | as F1 while down | node recovery path (existing), then unit relaunch |
| F3 | unit wedged — process up, HTTP not answering | unaffected | alias may stay LISTED (autodiscovery saw it before) while requests hang → the only genuinely dangerous class | **gap, gated**: the daemon's liveness/wedge math must probe media units with `GET /v1/models` reachability only (M0 §5 rule 4 — never a chat-token probe against a diffusion port). Daemon-side media liveness is a PRE-LIVE PREREQUISITE (checklist item E), not a post-hoc fix |
| F4 | flapping node | unaffected | every flap kills queued/in-flight media jobs (F1 + F2 repeatedly) | same; operator pauses the node via node-pause if flapping persists — pause semantics already skip parked nodes on cluster up |

**What is NOT failover** (stated so nobody builds it later by accident): no
chat→media or media→chat substitution of any kind; no second replica of a
media alias (a replica breaks the sticky-job routing rule — M0 §3); no
automatic relocation of the media unit onto a text node. The media surface is
allowed to be *down*; the text fleet never is, because of this shape.

## 5. Exact pre-live checklist (from hermes-features.md §2 last bullet, expanded)

Every item is a BLOCKING gate on the first `--take-node` apply. None of it is
automatable end-to-end in 2.24.0; A is the kill switch.

| # | Gate (doc wording) | Exact operational form |
|---|---|---|
| A | **operator OK, incl. held model switch** | A fresh, apply-specific sign-off on the board. This IS the live model switch that is on hold: N4's chat model is torn down and a diffusion model takes its place. Sign-off names the variant (image/video), the node, and the caps pair being written. Stale OKs do not carry across applies. |
| B | **weights downloaded Mac→NAS** | Stage the recipe's own `STAGING LIST`, verbatim. image: `black-forest-labs/FLUX.2-klein-9b-nvfp4` + base `FLUX.2-klein-9B`; video: `Lightricks/LTX-2.5-Diffusers` (the only repo that unit needs). Mac-side path truth: the Mac (uid 501) cannot write `/mnt/nas/hub` over NFS → repos land in `/Volumes/NAS/hub-mac/` and need a uid-1000 `mv` into `hub/` (M0 §6). Then node-local NVMe on the media node before boot (NAS is a STAGING source only — flash-next rule). |
| C | **licence checked** | Per the picked unit, recorded once per first live run: LTX-2.5 🔒 gated repo + LTX-2.x Community License (free commercial < $10 M aggregated ARR incl. affiliates, no competing products — legal-review item). FLUX.2-klein: BFL licence terms for the NVFP4 + base repos, read and recorded, not assumed. (Wan2.2 stays the Apache 2.0 fallback if either check fails.) |
| D | **no sandbox proof running** | No sandbox runs active when the switch executes. Two independent reasons: the switch takes 1 of 4 nodes and lowers caps, so a sandbox run would starve; and a sandbox run's in-flight requests break the drain's zero-in-flight precondition (§2) — the drain would refuse or the run would die mid-turn. |
| E | **tested way back → re-tested now** | Same session as the apply: (a) `hscc-cluster` test suite green at the apply-time checkout (offline gates incl. `test_media_4node_layouts.py`, `test_media_recipes.py`); (b) `hscc template preview` against the live cluster resolves clean — the M8 occupied/free 4th-node distinction, observed, not assumed; (c) 4/4 nodes green; (d) daemon media-liveness probe (F3 prerequisite) proven against a faked-wedge or by explicit code reading if the probe card has not shipped. |

## 6. Bootstrap/config deltas delivered with this design

- **D1 — caps-law correction in both template headers** and the two
  media-4node-layouts.md passages that claim apply lowers caps on its own
  (headers now state: 4/2 lands only on a fresh config or via
  `--force-caps`; restore is the pre-switch pair via the operator envs).
- **D2 — M6 client-default files** `hscc-cluster/templates/media/
  {ltx-video,flux-klein-gen}.yaml` per media-serving.md §4: client-facing
  defaults, not apply inputs, topology-free, one per alias.
- **D3 — this design doc.**
- **D4 — changelog fragment** (`changelog.d/t_5cb98093.md`).

Bootstrap itself takes NO change on this card: enabling the media provider
plugin surface (`video_gen/openai_compat`, and the images surface when
hermes ships it) must follow a media unit actually serving — designed as a
follow-up card (needs shape detection), not baked into bootstrap.sh blind.
The sparkrun `model_info.mode` mapping stays the M0 §8 Q4 upstream-PR track.

## 7. Follow-up cards (cut at completion)

1. **APPLY-RECLAIM** — `t_eaba8f04` — implement `--take-node` per §3 (guard
   order, quiesce, serving.json entry removal, rollback, env/`--force-caps`
   interaction; tests incl. the reclaim-occupied-node pin promoted from
   manual procedure to one verb).
2. **DAEMON-MEDIA-LIVENESS** — `t_f0f93e87` — F3 prerequisite: media-unit
   liveness = `GET /v1/models` reachability; wedge/strike math must not run
   chat-token probes against diffusion ports; unit-kill decision for a
   wedged media unit = relaunch only.
3. **BOOTSTRAP-MEDIA-ENABLE** — `t_c618b57b` — enable the media provider
   config (per-model capabilities already designed in the MEDIA 09 addendum
   §4) gated on a media unit being present in serving.json; wire model ids
   from D2.

## 8. What this design does NOT decide

- Which node IP plays N4 at apply time — operator input at the command.
- Any live timing. Applying is operator action, per card lineage M8 → here.
- Wan2.2 / other-tier template additions until the operator re-picks (§8 Q1
  is the standing gate).
- Facade, durable jobs, queue caps, retention (M0 §8 Q3 archived M2; cycle-2
  watch items only).
