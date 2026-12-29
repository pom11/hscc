# Media serving support matrix — GB10 (aarch64, sm_121)

Status: research answer for the 2026-10-30 media workstream (kanban t_165c208f).
Date: 2026-10-30. Sources are public upstream docs/issues/PRs, linked per row.

Scope: which candidate image/video models from the 2026-10-30 shortlist run on OUR
hardware — GB10 (DGX Spark: aarch64, compute capability 12.1 / `sm_121`, 128 GB
unified, ~273 GB/s) — under which server, in which weight format. Media units are
model servers with an OpenAI images/videos API; no ComfyUI on the nodes (operator
decision 2026-10-30). Weight formats in scope: `diffusers` (BF16/FP8 safetensors),
ModelOpt **NVFP4**, **FP8** (e4m3fn). ComfyUI single-file checkpoints are out of
scope. Model naming mirrors the public shortlist.

Servers evaluated:

1. **SGLang Diffusion** — `sglang serve --model-path …` (OpenAI `/v1/images/*`,
   `/v1/videos`). sparkrun already ships an sglang runtime family, so deployment
   friction is lowest here.
2. **vLLM-Omni** — `vllm serve <model> --omni` (OpenAI images API). Same CLI shape
   as vLLM for LLMs.
3. **Third servers** — TensorRT-LLM diffusion was checked (supports Qwen-Image-Edit-
   2511, Wan2.2, LTX-2) but is not shortlisted: its diffusion path targets
   sm_100-class parts, needs per-arch engine re-export for NVFP4, and no GB10/aarch64
   diffusion validation was found. The community `eugr/spark-vllm-docker` stack is
   vLLM-based (not a third server) but carries the one measured FLUX.2-on-GB10
   result — recorded in the FLUX.2-dev row.

## Hardware constraints that drive every row

- **C1 — NVFP4 FP4 GEMM on SM12.x.** FlashInfer's TensorRT-LLM FP4 backend
  (`flashinfer_trtllm`, the B200 default) rejects capability 120/121. Merged fix
  sgl-project/sglang#35739 makes the diffusion side default to `auto` (FlashInfer's
  sm_12x NVFP4 kernel) on SM120, and its gate `is_sm120()` tests *capability major
  == 12*, which covers sm_121 (sgl-project/sglang#30705 validation comment states
  this explicitly for GB10). On the LLM side, FlashInfer 0.6.18 `b12x` is enabled
  for SM121 too (sgl-project/sglang#38170). Practical rule: **NVFP4 GEMM works on
  GB10 only via the cudnn/cutlass/b12x FlashInfer backends, never trtllm**; set
  `SGLANG_DIFFUSION_FLASHINFER_FP4_GEMM_BACKEND=flashinfer_cudnn` where the default
  is wrong (docs.sglang.io quantization guide "Notes").
- **C2 — GB10-validated FP4 numbers exist.** The only fully GB10-validated FP4
  evidence in SGLang is kernel-level (sgl-project/sglang#30705, ran on GB10:
  cudnn FP4 GEMM 2.0–2.9× over BF16; caveat: cudnn *regresses below BF16 without a
  FlashInfer autotune warmup pass on sm_121*). No upstream end-to-end NVFP4
  image/video benchmark on GB10 was found → every NVFP4 model row below carries
  UNVERIFIED-on-GB10 unless a forum/PR says otherwise.
- **C3 — the flashiest working quant on GB10 today is ConvRot INT8.** SGLang's
  online `convrot_int8` JIT ops explicitly support "CC 9.0, 10.0 and 12.0 / 12.1
  (… DGX Spark)" with quality-validated models Qwen-Image, Qwen-Image-Edit,
  MiniMax-H3 (docs.sglang.io quantization guide). FP8 tensor cores work on all
  Blackwell (no caveat).
- **C4 — aarch64 wheels.** sglang: works on GB10/aarch64 (sgl-kernel 0.4.2.post2
  aarch64 wheel + torch 2.11/2.13 + flashinfer 0.6.11+, per #30705/#46390 reports;
  image `lmsysorg/sglang:v0.5.22-cu130` runs on 4× Spark, issue #46390). vLLM core:
  official aarch64 cu130 wheels exist (vllm release pages). **vllm-omni: no
  aarch64 wheel — docker build fails on `fa3-fwd` (x86_64-only wheel), issue
  vllm-project/vllm-omni#1121; community installs it manually from source.**
  Treat "vLLM-Omni on Spark" as DIY-then-test everywhere below.
- **C5 — memory.** 128 GB unified (~119–121 GiB usable) is generous: video models
  that "realistically need 80 GiB VRAM" per the vLLM-Omni quant RFC #1854 fit; the
  Qwen-Image-2.1 SGLang cookbook runs with all weights resident on Spark. No
  shortlist model OOMs a single Spark at its native resolution tier.

## Matrix

Verdicts: **runs** = upstream-verified on GB10/sm_12x; **runs-with-work** = format
+ arch supported upstream but no GB10 validation, or install/layout work needed;
**blocked** = upstream evidence it does not work. "Server: SGLD" = SGLang Diffusion,
"VO" = vLLM-Omni.

| model | server | weight format on GB10/sm_121 | evidence | verdict | notes |
|---|---|---|---|---|---|
| black-forest-labs/FLUX.2-dev-NVFP4 (mixed) | SGLD | ModelOpt NVFP4 (`--transformer-weights-path`, base FLUX.2-dev kept for BF16 TE+VAE) | quantization guide `modelopt-nvfp4` row (FLUX.2 + official repo, weights-path flow): docs.sglang.io/docs/sglang-diffusion/quantization.md; merged sgl#20137; Blackwell correctness sgl#23625; C1/C2 above | runs-with-work | UNVERIFIED on GB10 (docs validate B200/5090). Needs BF16 text encoder + VAE (~48 GB sidecar) — SGLang keeps them from the base repo automatically. trtllm backend must NOT be selected (C1). |
| black-forest-labs/FLUX.2-dev-NVFP4 (mixed) | VO | NVFP4 checkpoint path blocked; online FP8 in flight | vllm-omni RFC #1854: FLUX.2-dev NvFP4 "⏳ #7835 (blocked)" — SM120 test failed (`NVFP4 requires 2D tensor, got 3D` + packed weights never moved to GPU); FP8 D is open PR #3027 | blocked (NVFP4) / not-yet (FP8) | The RFC's own RTX-5090 test = closest arch to ours and it failed. Do not plan on FLUX.2 via vLLM-Omni this cycle. |
| black-forest-labs/FLUX.2-dev-NVFP4 (mixed) | vLLM (spark-vllm-docker) | torchao W4A4 NVFP4 quantized **on the fly** (not the official NVFP4 ckpt) | forums.developer.nvidia.com t376106 (measured on GB10 sm_121a): ~3× over BF16, 28 steps 1024² ≈ 45 s; steady ~66 GB vs ~112 GB BF16; PR eugr/spark-vllm-docker#313 | runs (community) | GB10-MEASURED. But: official prequantized `modelopt_fp4` path fails on sm_121a (diffusers unpack bug — forum + RFC agree); needs `mslk` dep; CUDA 13. First quant pass spikes to BF16 size. |
| black-forest-labs/FLUX.2-klein-9b-nvfp4 | SGLD | NVFP4 raw export — same loader family as FLUX.2-dev NVFP4 | SGLang supports FLUX.2-Klein family (compatibility matrix lists FLUX.2-Klein, docs.sglang.io/diffusion/compatibility_matrix.html); modelopt-nvfp4 row covers "FLUX.2"; C1/C2 | runs-with-work (likely) | UNVERIFIED: the ModelOpt published-checkpoint table covers FLUX.2-dev, not klein-9b-nvfp4 specifically; klein's NVFP4 repo layout needs a load test. 9B DiT (~6 GB NVFP4) = fastest SGLang image option. |
| black-forest-labs/FLUX.2-klein-9b-nvfp4 | VO | GGUF verified (out of format rules); NVFP4 untracked | RFC #1854 rows: FLUX.2-klein GGUF ✅ #1285; no NVFP4 row | blocked-for-our-use | GGUF is excluded by the shortlist's own standard-model rule. Adjacent: FLUX.3 Image Klein ships FP8(`fp8r`)+NVFP4 variants with an SGLang cookbook (docs.sglang.io/cookbook/diffusion/FLUX/FLUX.3.md) — candidate for re-pick. |
| unsloth/Qwen-Image-2.1-FP8 | SGLD | FP8 (serialized component or online `--component-quantizations.transformer fp8`); BF16 native fully Spark-validated | Qwen-Image-2.1 cookbook (docs.sglang.io/cookbook/diffusion/Qwen-Image/Qwen-Image-2.1): **DGX Spark 128 GB row, resident weights, Torch SDPA, gen 35.36 s / edit 42.23 s**, verified with torch 2.13.0+cu130; FP8/NVFP4 exports "checked on B200" | runs (BF16) / runs-with-work (FP8) | The only shortlist tier with a published GB10 latency row at native precision. FP8 on Spark halves DiT memory; speed gain unlikely on a bandwidth-bound GB10 (cookbook/PR #3700 both note FP8 buys headroom, not speed). |
| unsloth/Qwen-Image-2.1-FP8 | VO | FP8 online verified for Qwen-Image family | RFC #1854: Qwen-Image FP8 D ✅ #1034 (`img_mlp` skip recommended); Qwen-Image-2512 same arch; docs.vllm.ai vllm-omni online-quantization page (SM100+ table) | runs-with-work | Qwen-Image-**2.1** is newer than the 2512 rows — same family, but no explicit 2.1 row = UNVERIFIED on VO at any arch; plus C4 install work. |
| Bedovyy/Qwen-Image-Edit-2511-NVFP4 | SGLD | ModelOpt NVFP4, full-repo `--model-path` | quantization guide published-checkpoint table row "NVFP4 / Qwen/Qwen-Image-Edit-2511 / **lmsys/qwen-image-edit-2511-modelopt-nvfp4-sglang** / BF16-vs-NVFP4 B200 comparison" | runs-with-work | Prefer the **lmsys** repo over Bedovyy's third-party NVFP4 (same weights, self-describing ModelOpt config, documented loader path). UNVERIFIED on GB10 (C2); use cudnn FP4 backend (C1). |
| Bedovyy/Qwen-Image-Edit-2511-NVFP4 | VO | BF16 edit API works; FP8 D supported; NVFP4 untracked | vllm-omni Image Edit API doc shows `vllm serve Qwen/Qwen-Image-Edit-2511 --omni`; RFC #1854 Qwen-Image-Edit FP8 ✅ #1034; NvFP4 S rows are "Blackwell only (sm_100)" per RFC hardware section | runs-with-work (FP8) | NVFP4 on VO: no row at all = not supported. NVFP4 checkpoint itself loads as diffusers — but no VO kernel path. |
| T5B/Z-Image-Turbo-FP8 (e4m3fn) | SGLD | FP8 (online `fp8` validated for Z-Image-Turbo; offline component folder supported) | quantization guide `fp8`/online row "Z-Image-Turbo (validated)"; Z-Image-Turbo cookbook docs.sglang.io/cookbook/diffusion/Z-Image/Z-Image-Turbo.md | runs-with-work | Tiny DiT (6 GB) — fastest T2I tier; FP8 works everywhere FP8 tensor cores do. T5B repo = community diffusers FP8 conversion; UNVERIFIED (any server), needs layout check vs official `Tongyi-MAI/Z-Image-Turbo`. |
| T5B/Z-Image-Turbo-FP8 (e4m3fn) | VO | FP8 online ✅ for Z-Image | RFC #1854: Z-Image FP8 D ✅ #1034; online-quantization docs (Qwen-Image and Z-Image validated) | runs-with-work | C4 install work; T5B checkpoint layout UNVERIFIED. |
| lmsys/qwen-image-edit-2511-modelopt-nvfp4-sglang | SGLD | ModelOpt NVFP4 full repo, `--model-path` direct (canonical flow) | quantization guide table (row above) + "Direct `--model-path` loading is the canonical path for full Qwen Image ModelOpt NVFP4 repos"; B200 CI case for the 2512 sibling | runs-with-work | **Top NVFP4 edit candidate.** Same GB10 caveats C1/C2; keep `--dit-layerwise-offload` available, SGLang supports it for ModelOpt. sparkrun already has the sglang runtime → smallest deployment delta. |
| lmsys/qwen-image-edit-2511-modelopt-nvfp4-sglang | VO | not supported (NVFP4 not wired for this pipeline) | RFC #1854 has no Qwen-Image-Edit NVFP4 row; NvFP4 S limited to Blackwell sm_100 rows | blocked | Use SGLD for this checkpoint. |
| Wan-AI/Wan2.2-T2V-A14B-Diffusers (+ nvidia/Wan2.2-T2V-A14B-Diffusers-NVFP4) | SGLD | diffusers BF16 ✅; ModelOpt FP8 transformer override ✅ (`lmsys/wan22-t2v-a14b-modelopt-fp8-sglang-transformer`); NVFP4 override ✅ (`…-nvfp4-sglang-transformer`, primary transformer only, transformer_2 stays BF16) | compatibility matrix (Wan2.2 T2V A14B, 480/720p); quantization guide ModelOpt table rows FP8+NVFP4 Wan2.2; NVFP4 row notes default backend `flashinfer_trtllm` → MUST override to cudnn/cutlass on GB10 (C1) | runs-with-work | UNVERIFIED on GB10 (docs benchmark B200). nvidia/…-Diffusers-NVFP4 = ModelOpt-format repo, same family → likely loads via `--component-paths.transformer`; UNVERIFIED, prefer the lmsys transformer override + base Wan repo. MoE dual-transformer: keep `transformer_2` BF16 per docs. |
| Wan-AI/Wan2.2-T2V-A14B-Diffusers | VO | BF16 supported ✅; ModelOpt FP8 S merged (#3305); online FP8 in flight (#2920/#7825 text-encoder) | vllm-omni supported-models table (`WanPipeline`: Wan2.2-T2V-A14B, TI2V-5B) + recipe Wan2.2-T2V.md; RFC #1854 Wan 2.2 rows | runs-with-work | C4 install work; no GB10 validation found. Video ≈ 80 GiB working set → fits unified memory (C5). |
| Lightricks/LTX-2.5 🔒 (NVFP4) | SGLD | online `--quantization fp8` supported ✅; **NVFP4 not in supported list** | LTX-2.5 cookbook (docs.sglang.io/cookbook/diffusion/LTX/LTX2.5.md: `Lightricks/LTX-2.5-Diffusers`, fp8 halves DiT, −18 GB peak); modelopt-nvfp4 supported-models list has no LTX entry | runs-with-work (FP8) / blocked (NVFP4) | The shortlist's LTX-2.5 NVFP4 variant has no SGLang kernel path today. Serve BF16/FP8 from `LTX-2.5-Diffusers` instead; NVFP4 = watch upstream. |
| Lightricks/LTX-2.5 🔒 (NVFP4) | VO | `LTX2Pipeline` supported ✅ (LTX-2.5-Diffusers); online FP8 ✅ for LTX-2 (DiT #3700, Gemma3 encoder PR #7832); NVFP4 no row | vllm-omni supported-models (`LTX2Pipeline` + recipes/LTX/LTX-2.5.md); RFC #1854 LTX-2 FP8 ✅ + encoder-FP8 validation tables | runs-with-work (FP8) / blocked (NVFP4) | Same conclusion as SGLD: FP8 is the format for LTX on either server. |

Row count: 18 (8 shortlist models × {SGLD, VO} + 2 extra rows recording the
GB10-measured vLLM/torchao FLUX.2 route and the FLUX.2-klein VO row).

## Shortlist recommendation

Per tier, top pick given GB10 reality (server + format):

- **Image generation: `Qwen/Qwen-Image-2.1` (native BF16 or FP8 components) under
  SGLang Diffusion.** The only row with a published DGX Spark number (35.4 s/image
  at native precision, all-resident, verified on the exact arch/OS). FP8 halves
  DiT memory for co-tenancy; do not expect FP8 speedup on a bandwidth-bound GB10.
  Backup speed pick: FLUX.2-klein NVFP4 on SGLang (~6 GB DiT) — UNVERIFIED, needs
  a load test but sits entirely inside supported loader + kernel paths (C1/C2).
- **Image editing: `lmsys/qwen-image-edit-2511-modelopt-nvfp4-sglang` under SGLang
  Diffusion** (`--model-path`, cudnn FP4 backend). Official, self-describing NVFP4
  repo with the canonical loader path; supersedes the Bedovyy third-party NVFP4
  (same base weights, fewer format gambles). If the first GB10 smoke test trips on
  FP4 kernels, fall back to BF16 + `convrot_int8` (C3) — explicitly GB10-capable.
  FLUX.2-dev stays "runs-with-work" via the weights-path flow; only the
  torchao-on-the-fly variant has a real GB10 number (45 s, community image).
- **Video: `Wan-AI/Wan2.2-T2V-A14B-Diffusers` + lmsys ModelOpt FP8 (or NVFP4 with
  cudnn backend) transformer override under SGLang Diffusion.** Most-documented
  video row on both servers; fits unified memory. FP8 is the safer quant than
  NVFP4 on sm_121 until someone measures. **LTX-2.5 must be served from
  `LTX-2.5-Diffusers` in BF16/FP8, not the NVFP4 build** — no NVFP4 path exists on
  either server for LTX.

Cross-cutting: **SGLang Diffusion is the media server for the fleet.** It has (a)
the sglang runtime already in sparkrun, (b) the published GB10 validation (kernel
+ one model recipe), (c) the only working NVFP4 loading story on sm_121. vLLM-Omni
stays a credible second source once `fa3-fwd`/aarch64 packaging (its #1121) is
resolved upstream — track it, don't build on it yet.

## UNVERIFIED claims (explicit flags)

1. Every NVFP4 model row (FLUX.2-dev, FLUX.2-klein, Qwen-Image-Edit-2511 NVFP4,
   Wan2.2 NVFP4) — no upstream end-to-end GB10/sm_121 image/video NVFP4 benchmark
   exists; verified claims stop at B200/RTX-PRO-6000(kernel level on GB10).
   GB10 readiness rests on C1's arch-gate argument + #30705's GB10 kernel numbers.
2. `is_sm120()` covering sm_121 is per #30705's author comment + #38170's
   "capability major == 12" wording — not re-read from current main in this card.
3. FLUX.2-klein-9b-nvfp4 loader compatibility (repo layout vs `--transformer-weights-path`).
4. nvidia/Wan2.2-T2V-A14B-Diffusers-NVFP4 loadability as a ModelOpt component repo.
5. T5B/Z-Image-Turbo-FP8 checkpoint layout vs SGLang serialized-FP8 expectations.
6. unsloth/Qwen-Image-2.1-FP8 under vLLM-Omni (2.1 not in any VO row).
7. vLLM-Omni functioning at all on GB10 after the manual #1121 workaround (a user
   reported successful install, not a model run).
8. vLLM/torchao FLUX.2 GB10 numbers are a community forum post + open PR
   (eugr/spark-vllm-docker#313), not upstream vLLM.
9. TRT-LLM exclusion is absence-of-evidence on GB10 diffusion, not a documented
   failure.

---

# Addendum — MEDIA 09 (2026-12-27, card t_a0d78a25): the five video tasks × server API × the Hermes `video_generate` surface

Question answered: which of **T2V** (text→video), **I2V** (picture→video),
**FLF2V** (first+last frame), **extend** (continue an existing clip) and **V2V
edit/restyle** (replace/restyle an existing clip) does a media server we can run
expose *in its API today*, with which checkpoints, memory, licence — and how
that lines up with what a Hermes ≥ v1.1.1 `video_generate` tool can send and
what our `hscc-plugins/video_gen/openai_compat` provider actually puts on the
wire. Read-only research; **nothing here was executed on GB10 — every
GB10-readiness statement below inherits §C2's UNVERIFIED flag unless it says
otherwise.**

## 1. What the SGLang Diffusion `/v1/videos` API can express (server-side truth)

Primary source: docs.sglang.io/docs/sglang-diffusion/api/openai_api (video
section + task selection) and
docs.sglang.io/docs/sglang-diffusion/support_new_models (task semantics).

- **Task enum** (SGLang extension `task_type`, per-server): `T2V`, `I2V`,
  `TI2V` (image conditioning optional), **`V2V`** (requires video input),
  **`F2V`** ("F2V denotes video-prefix conditioning" — i.e. *extend* is a
  first-class task in the API). Unsupported task / missing conditioning →
  HTTP 400; omitting `task_type` lets the server pick when unambiguous.
- **Discovery:** `GET /v1/models` reports per served model `task_type` (default)
  and `supported_task_types` — the fleet can gate capabilities per model
  instead of hard-coding them (matters for the plugin, §4).
- **Input fields** (`POST /v1/videos`, JSON or multipart):
  images — `input_reference` (upload) or `reference_url`;
  **video — `video_reference` (upload), `video_url`, `video_path`**
  (python/sglang/multimodal_gen/runtime/entrypoints/openai/video_api.py, main);
  plus `seconds`/`fps`/`num_frames`, `size`, `seed`, `negative_prompt`,
  `guidance_scale(_2)`, `num_inference_steps`, `flow_shift`,
  `enable_teacache`, `enable_frame_interpolation(_exp/_scale/_model_path)`,
  `enable_upscaling(_model_path/_scale)`, `output_quality/compression`,
  `x264_preset`, `preview_interval`, `enhance_prompt`, `allow_dynamic_batching`.
- Model-specific fields (e.g. MiniMax-H3's `conditions`, LTX's
  `auto_duration`) ride in `extra_body` / multipart `extra_params` and are
  forwarded **only when the active model declares them**.
- Job semantics match media-serving.md §2 (process-local job store, sticky
  poll/content routing to the accepting unit — the reason our provider fails
  fast on poll-404).

The server API is therefore **not** the bottleneck for edit/extend: the fields
and task enum exist. The bottleneck is (a) which *pipelines* implement
`V2V`/`F2V`/FLF2V, and (b) that our plugin sends none of it (§4).

## 2. Capability × model matrix (video), server-API view

Verdicts are about the **exposed API**, not output quality. "upstream-only"
= the capability exists at the model/ComfyUI level but no server task or
request path was found in the SGLang docs. Memory numbers are the vendors'
own reference-rig figures (never GB10 → UNVERIFIED here).

| model (SGLD unless noted) | T2V | I2V/TI2V | FLF2V | extend (F2V) | V2V edit/restyle | memory (vendor reference) | licence | links |
|---|---|---|---|---|---|---|---|---|
| **Wan2.2** T2V-A14B / I2V-A14B / TI2V-5B (+ S2V-14B, offline-native, audio-driven) | ✅ | ✅ (I2V-A14B; TI2V-5B 720p@24) | ✗ no task/checkpoint | ✗ | ✗ | "≥80 GB VRAM" single-GPU note, official card; §C5 says our 128 GB unified fits | **Apache 2.0** (card verbatim) | docs.sglang.io/cookbook/diffusion/Wan/Wan2.2.md · huggingface.co/Wan-AI/Wan2.2-T2V-A14B |
| **LTX-2.5** (`LTX2Pipeline`/`LTX2TwoStagePipeline`, `LTX-2.5-Diffusers`) | ✅ **+ native audio muxed** | ✅ TI2V | ✗ server-side; upstream-only (`KeyframeInterpolationPipeline`, hosted-API `last_frame_uri`, ComfyUI `video_ltx2_5_flf2v`) | ✗ upstream-only (extend = ComfyUI guide trick) | ✗ | BF16 DiT loads 35.4 GB / run peaks 71.1 GB @960×544·49f; `--quantization fp8`: 18.1 GB / 53.5 GB (headroom, not speed) | **LTX-2.x Community License**: free commercial < $10 M ARR (aggregated incl. affiliates); ≥ $10 M paid agreement; no competing products; code Apache 2.0, weights not | docs.sglang.io/cookbook/diffusion/LTX/LTX2.5.md · ltx.io/model/license · github.com/Lightricks/LTX-2 (LICENSE-2_x) |
| **MiniMax-H3** (`--model-variant fl2va` / `ref2va` / both) | ✅ `t2va` | ✅ (fl2va takes first, last or **both** keyframes) | ✅ `fl2va` task | — not a separate task (keyframe refs + video refs go via `ref2va`) | ✅ as a **documented `ref2va` use case** ("Video-to-video (V2V) is a supported ref2va use case"): image/video/audio references, optional keyframes | 4–15 s @ 768p short edge, 24 fps; BF16 DiT 61.7 GB; reference peak 94–97 GB/GPU on 8×MI300X/MI355X (50 steps); GB200/GB300 Python-form recipes, **GB300 verified for single-host T2VA only; Ref2VA unverified upstream; GB10 has no recipe — UNVERIFIED** | **MiniMax H3 Community License** (gated HF repo): grant is **worldwide EXCEPT EU, UK, South Korea, US**; separate written authorisation > $20 M/yr revenue; commercial UI must display "MiniMax H3". Encoder Qwen3-VL-32B is Apache 2.0 | docs.sglang.io/cookbook/diffusion/MiniMax/MiniMax-H3.md · huggingface.co/MiniMaxAI/MiniMax-H3/blob/main/LICENSE |
| **Wan-Animate-2** (SGLD) | — | ref image + **ref video** animation transfer | ✗ | ✗ (output length = resampled reference-video length) | ◐ identity/motion transfer, not free-form edit/restyle; keeps reference audio track (`enable_audio`) | see cookbook (not checked for this card) | inherits Wan family (check per checkpoint) | docs.sglang.io/docs/sglang-diffusion/api/openai_api.md (Wan-Animate-2 notes) |
| **LongCat-Video** 13.6B (Meituan) | ✅ model-native | ✅ | ✗ | ✅ **native video-continuation** (multi-condition-frame task, minutes-long rollouts, interactive per-prompt continuation) | ✗ | no published SGLang numbers (no integration) | **MIT weights** — the cleanest "company use, full stop" video licence found | github.com/meituan-longcat/LongCat-Video · arxiv.org/abs/2510.22200 — **no SGLang/vLLM-Omni/diffusers pipeline found → not servable on our units today** (secondary-source confirmation, UNVERIFIED) |
| **Helios** 14B family | ✅ | ✅ | ✗ | ◐ chunk-autoregressive, minute-scale (V2V in the roundup's task list) | ✅ `V2V` per task list | none published in the source seen | **Apache 2.0** (per the same secondary roundup — not re-read) | secondary source only (community roundup claiming SGLang + vLLM-Omni integrations, incl. a text-only `/v1/realtime/video` on vLLM-Omni). **UNVERIFIED — no SGLang cookbook row found; verify before any planning.** |
| **Cosmos3** (`nvidia/Cosmos3-Nano-*`) | ✅ | ✅ Sim checkpoints | ✗ | ◐ causal-chunk rollouts with committed history (world-model semantics) | ◐ Sim-Transfer = **control-video** + prompt transfer; Transfer-Auto = multiview clips | per-checkpoint, "Nano" class | NVIDIA Open Model License family (licence terms not re-read this card — UNVERIFIED) | docs.sglang.io/cookbook/diffusion/Cosmos/Cosmos3 |
| **HunyuanVideo-1.5** 8.3B | ✅ | ✅ | ✗ | ✗ | ✗ | consumer-GPU class per secondary sources | Tencent **Hunyuan Community License** — secondary sources report territory exclusions (EU/UK/KR) + an output-improvement ban: fails "unconditional company use" until legal reads it — UNVERIFIED | github.com/Tencent-Hunyuan/HunyuanVideo-1.5 (LICENSE) — not re-read this card |

Niche surfaces seen and set aside (not edit/extend): ABot-World Iris
(image + keyboard-action DSL), SANA-WM (first frame + camera action DSL,
streaming world model), MOVA (speaking-head i2v), SANA-Video 2B (cheap T2V).

### "Newer model fitting 128 GB whose licence allows company use" — the honest answer

- **Unconditional company use + permissive licence + fits:** **Wan2.2**
  (Apache 2.0) is still the only fully-clean video licence we can serve today —
  but it has **no FLF2V, no extend, no V2V**. For those three tasks Wan2.2 is
  simply not an option, task- or checkpoint-side.
- **LTX-2.5** (fits with fp8 headroom, +native audio) is company-usable
  **only below $10 M aggregated ARR** and never in competing products —
  operator-ARR-dependent, legal-review item.
- **MiniMax-H3** is the *only* checkpoint family exposed by a server we run
  that covers T2V + I2V + **FLF2V** + **V2V** in one family — but its
  community licence **excludes EU/UK/KR/US** and adds >$20 M + attribution
  conditions. If the operating entity is EU-established this path is a
  licensing blocker, not a deployment question. (Deployment is also UNVERIFIED
  on GB10.)
- **LongCat-Video** (MIT, native continuation = the extend task we lack) is
  the right thing to *want* — but has no server integration upstream at all,
  so it is an upstream/sparkrun request, not a serveable unit.

## 3. What a Hermes ≥ v1.1.1 `video_generate` can send, vs what openai_compat sends

Source: `tools/video_generation_tool.py` + `agent/video_gen_provider.py`
(`MEDIA_INPUTS`/`MEDIA_TUNABLES`/`MEDIA_EXCLUSIVE`) in the 1.1.x tool lineage —
the local 1.0.8+ checkout; treat the v1.1.1 delta as UNVERIFIED surface drift.
The tool builds its schema dynamically from the active provider's
`capabilities()`; params outside the declared surface are **refused, never
silently dropped**.

| Hermes tool input | gated by | openai_compat today (wire field) |
|---|---|---|
| `prompt`, `duration`, `aspect_ratio`, `resolution` | base | ✅ `prompt`, `seconds`, `size` (tier×AR table) |
| `image_url` (first frame) | `modalities: image` | ✅ `reference_url` (http) / `input_reference` bytes (data: or local path) |
| `negative_prompt`, `seed` | `supports_*` | ✅ `extra_body.negative_prompt` / `extra_body.seed` |
| `end_image_url` (**FLF2V**) | capability | ❌ not declared, not mapped — no `task_type`, no second-image field is ever sent |
| `reference_image_urls` (>1) | `max_reference_images` | ❌ hard-codes 0; `generate()` keeps only `image_url`/first element |
| `reference_video_urls` / `reference_audio_urls` | `max_reference_videos/audios` | ❌ — server already has `video_reference`/`video_url`; audio refs are model-specific (`conditions`, MiniMax-H3) |
| `video_url` + `source_request_id` (**edit a clip**; chain a prior job's output) | `video_input` spec (`MEDIA_INPUTS`) | ❌ — despite the server accepting `video_reference`/`video_url`/`video_path` |
| `audio_url` (avatar/audio-driven) | `audio_input` spec | ❌ — no first-class server field found (closest: Wan2.2-S2V offline, LongCat-Avatar no server) |
| `camera_motion` | capability | ❌ — and no server-side request field found for any shortlist model: refuse-and-document, no card |
| `audio` (generate sound) | `supports_audio` | ❌ False — yet LTX-2.5 and MiniMax-H3 **mux native audio into the MP4 by default**; the flag is cosmetic, but declaring truth unlocks correct tool descriptions |
| `upscale` | `supports_upscale` | ✅ (t_5eac6299) — maps to the pin's `enable_upscaling`; the companions ship as `upscaling_model_path`/`upscaling_scale` via `model_options` (matrix §1's `enable_` spelling is the tool/config key, the plugin maps it) |
| `fps`/`num_frames`, `task_type`, `guidance_scale`, frame-interpolation, `x264_preset`, `output_quality` | — (provider-side, not tool inputs) | ◐ (t_5eac6299) — `fps`/`num_frames`/`x264_preset`/`output_quality` pass through via `model_options` / `video_gen.openai_compat.tunables` (opt-in, verbatim, Q5); `task_type` ships only on routed edits; `guidance_scale`/frame-interpolation still never sent |

Reading: the plugin is a correct **T2V/I2V-only** client of a server that
already speaks more. Everything FLF2V/edit needs server-side either exists
(MiniMax-H3 tasks) or exists as fields (`video_url`) awaiting a pipeline that
implements the task.

## 4. Proposed cards — one per missing plugin input

Each card is plugin-scoped (`install/hscc-plugins/video_gen/openai_compat`)
unless noted; none may be scheduled before its model row has a GB10 smoke
(§C2). Capability declarations must move to **per-model** config
(`video_gen.openai_compat.models.<id>.capabilities`) — a single global
`capabilities()` cannot describe a fleet where Wan2.2 (no FLF2V) and
MiniMax-H3 (all of it) share the provider.

- **MEDIA-09a — video_gen(openai_compat): pass a last frame (`end_image_url`)** —
  declare the capability when the served model supports FLF2V; map to
  `task_type=fl2va` + second image field. Server support today: MiniMax-H3
  only (licence-gated, §2). Blocked-by: per-model capabilities refactor.
- **MEDIA-09b — video_gen(openai_compat): edit a clip (`video_url` +
  `source_request_id`)** — declare a `video_input` spec; map the source clip
  to `video_reference` (bytes/local) or `video_url` (http) with
  `task_type=v2v`. Server: fields exist; documented V2V use case = MiniMax-H3
  `ref2va`. *Extend* (`task_type=f2v`) shares this wire family — track, no
  implementing pipeline found yet (closest model-native: LongCat-Video, no
  server).
- **MEDIA-09c — video_gen(openai_compat): multi-reference inputs
  (`reference_image_urls`/`_video_urls`/`_audio_urls`)** — raise
  `max_reference_*` per model and map lists to the model-specific
  `conditions` (MiniMax-H3 ref2va) via `extra_body`/`extra_params`. Also
  absorbs `audio_url` (avatar): no server field found — refuse with an
  explicit "model has no audio_input spec" until one exists.
- **MEDIA-09d — video_gen(openai_compat): audio output + server tunables** —
  set `supports_audio` per model (true: LTX-2.5, MiniMax-H3), and pass
  `enable_upscaling`/`fps`/`num_frames`/`x264_preset`/`output_quality` through
  `extra_body` where the operator config or tool args request them.
- (No card: `camera_motion` — nothing server-side to wire, refuse-and-document.)

Fleet-level outcome, stated plainly: on licences that survive legal review
with zero conditions, our nodes can today do **T2V and I2V (Wan2.2,
Apache 2.0)**; the first-frame/last-frame, extend and edit asks each need
either a conditional-licence model (MiniMax-H3 territory block, LTX-2.5 ARR
cap) or an upstream integration that does not exist yet (LongCat-Video
continuation, F2V pipeline). Nothing about that is a GB10 hardware limit —
128 GB unified is not the constraint for any row above (§C5 + vendor numbers).

## 4.1 EXTEND (`task_type=f2v`) — tracked, not implemented (t_008d5848)

The decision for the *extend* path, written down so the next implementer
does not re-research it:

1. **The enum and wire semantics are a done deal.** `F2V` is a first-class
   `task_type` in the SGLang Diffusion server API — "F2V denotes video-prefix
   conditioning" (§1) — i.e. continue an existing clip. It shares the `V2V`
   wire family: source clip via `video_reference` (multipart upload),
   `video_url` or `video_path`, per
   `python/sglang/multimodal_gen/runtime/entrypoints/openai/video_api.py`.
   Unsupported task or missing conditioning is the server's HTTP 400;
   discovery is per-model via `supported_task_types` on `GET /v1/models`.
2. **No implementing pipeline exists.** No pipeline in SGLang Diffusion
   `multimodal_gen` was found that implements `F2V`. The server accepts the
   shape; nothing behind it fulfils it. The gap is pipeline-side (and
   model-side), never wire-side.
3. **Closest model-native candidate: LongCat-Video** (Meituan, 13.6B, **MIT**
   weights — §2 row): native video-continuation (multi-condition-frame,
   minutes-long rollouts) is exactly the extend task. **No server
   integration** — no SGLang/vLLM-Omni/diffusers pipeline found, so it is
   not servable on our units today.
4. **Recommendation: track upstream SGLang Diffusion releases for an `F2V`
   pipeline; do NOT stub an implementation.** A client-side stub would
   render a fresh T2V clip and pass it off as a continuation — a silently
   wrong answer, which the pin test below exists to prevent. Re-check on
   each SGLang Diffusion release note: an `F2V`-implementing pipeline, or a
   LongCat-Video pipeline landing in `multimodal_gen`.
5. **CI knows the path is expected-but-skipped.**
   `hscc_daemon/tests/test_video_f2v_extend_expected_but_skipped.py` (listed
   in `.github/scripts/leg_split.py`, `hscc_daemon` leg) pins the contract:
   no `task_type` — and specifically never `f2v` — reaches the wire from the
   `openai_compat` provider, extend-shaped inputs (`video_url`,
   `video_reference`, `video_path`) are dropped, not forwarded, and the
   capability surface keeps `video` out of `modalities`. It is a *passing*
   assertion that the gap still holds, not a `skip()` that hides drift. When
   it reddens, the real work is §4 MEDIA-09b's mapping (per-model
   capabilities + a genuine pipeline), and this file is deleted.

Until then the honest user-facing answer to "extend this clip" is: the
provider renders a new clip; continuation is not supported by any served
model. Say so rather than let the task quietly mean something else.

## 5. UNVERIFIED flags added by this addendum

1. **Nothing video here ran on GB10/sm_121.** Every memory/time figure is the
   vendor's own rig (H200/MI300X/80-GB-class). Bandwidth-bound GB10 will
   differ; §C2's kernel-level argument is the only GB10 evidence.
2. Hermes v1.1.1's exact tool surface: read from the 1.0.8+11 lineage
   (`video_generation_tool.py` docstrings + `MEDIA_*` tables); the 1.1.1
   delta was not diffed.
3. Helios SGLang/vLLM-Omni integration — secondary roundup only, no
   cookbook/pipeline row found.
4. LongCat-Video "no server integration" — absence-of-evidence across one
   roundup + SGLang cookbook browsing; not a documented "unsupported".
5. MiniMax-H3 memory fit on a single GB10: the 61.7 GB BF16 DiT plus
   Gemma/Qwen-VL encoder resident vs 128 GB unified — plausible, untested;
   no GB10 recipe exists upstream (Grace Blackwell recipes are GB200/GB300
   trays).
6. Cosmos3 / HunyuanVideo-1.5 licence terms — named, not re-read this card.
7. `F2V` pipelines: the task enum + semantics are documented; *which*
   shipped pipeline implements F2V was not exhaustively enumerated (none
   found in the video cookbooks browsed).
