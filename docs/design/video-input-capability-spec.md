# `video_input` capability spec + `task_type` enum — contract for `video_gen(openai_compat)`

**Card:** t_fb4ca852 (MEDIA-09b decomposition, card b of the MEDIA 09 addendum,
`docs/design/media-serving-support-matrix.md` §4).
**Date:** 2026-12-27. **Status:** contract only — field names, enum wire values and the
mapping this card's follow-up implementation (t_53172652) must follow. **No
implementation code lives here.**
**Consumes:** the MEDIA 09 addendum (server/task/licence facts), the per-model
capabilities registry of PR #1127 / PR #1128 (same registry pattern, MEDIA-09a).

Server-side truth is read first-hand from `sgl-project/sglang` @ main (2026-12-27):
`python/sglang/multimodal_gen/configs/task_type.py` (the task enum) and
`python/sglang/multimodal_gen/runtime/entrypoints/openai/video_api.py` (the
`POST /v1/videos` request surface). Hermes-side truth from two first-hand hermes-agent lineage checkouts of
`agent/video_gen_provider.py` + `tools/video_generation_tool.py`: 1.0.7+170-
canary (the `MEDIA_INPUTS`/`MEDIA_TUNABLES`/`MEDIA_EXCLUSIVE` constants) and
v1.1.1+canary (`check_media_request` + `_media_parameters` — the media-spec
validator of §1.1 does **not** exist in 1.0.7 or 1.0.8; it first appears with
1.1.0). This contract pins the **1.1.x line**, which is what the 2.24.0 plugin
ships against; the remaining post-1.1.1 delta stays an UNVERIFIED surface
drift, same flag as addendum §5.2.

## 1. The `video_input` capability entry

`video_generate` (Hermes core) gates the `video_url` and `source_request_id`
tool parameters on ONE thing: `capabilities()` containing a **`video_input`** key
whose value is a dict (core `MEDIA_INPUTS = (("video_url", "video_input", "video"),
("audio_url", "audio_input", "audio"))`; the schema builder includes a param only
when `isinstance(caps.get(cap), dict)`). Params outside the declared surface are
refused, never silently dropped — so a model without the entry simply cannot be
asked to edit a clip.

### 1.1 Spec dict — keys and meaning

Two core consumers read the spec dict, and the table below is **complete** for
both: the validator (`check_media_request` + `_media_parameters`, v1.1.x line)
and the tool schema builder (`_media_input_schema` +
`_widen_resolution_for_media`). A key outside this table changes nothing in
core and is reserved for the plugin.

| key | read by | semantics |
|---|---|---|
| `params` | validator + schema | the only `MEDIA_TUNABLES` names that may ride with a clip edit: `duration`, `aspect_ratio`, `resolution`, `negative_prompt`, `audio`, `seed`, `upscale`. Anything else passed with `video_url` is refused by core. The op's description line advertises exactly this list ("other params with it: …"). |
| `resolutions` | validator + schema | resolutions allowed with the media input (widens the tool enum; media tiers may differ from the text path). Missing/empty refuses **every** resolution the moment one is passed. |
| `aspect_ratios` | validator | allowed `aspect_ratio` values with the media input. The tool's top-level `aspect_ratio` enum comes from the capabilities' own `aspect_ratios` (the text path); a media call is judged against **this** spec-level list instead — see the companion rule under §1.3. |
| `min_duration` / `max_duration` | validator | bound `duration` **when present**; absent = unbounded client-side (the fleet stance — see the Q5 note below). |
| `requires_image` | validator | used by `audio_input` only (avatar: `image_url` mandatory). **Not set for `video_input`** — core rejects `image_url` combined with `video_url` anyway (`MEDIA_EXCLUSIVE`). |
| `accepts_model_options` | validator | truthy lets `model_options` ride alongside the media input; false/absent refuses it (`model_options cannot be combined with …`). **Not set for `video_input` today.** |
| `reference_keys` | validator | names from `MEDIA_EXCLUSIVE` this media op may take beside the clip — the exception grant to the mutual-exclusion check. **Not set for `video_input` today**; a ref2va-style reference list is MEDIA-09c territory, not this spec. |
| `note` | schema | the description line shown to the model for this operation. |
| `operations` | schema | per-operation map; an entry may carry `default_resolution`, which replaces the tool's advertised default resolution on the media path. **Unused by this fleet** — listed only so the table stays complete. |

`min_duration` / `max_duration` are never **written** on a fleet spec: ruling
Q5 (`docs/design/media-serving.md` §8) forbids client-side length caps — the
server clamps (MiniMax-H3: 4–15 s). That is fleet **policy**, not a core
limitation: core honours both keys whenever a spec declares them. Same stance
as the plugin's `capabilities()`, which carries neither key on purpose.

The plugin adds one key of its own:

| key | type | semantics |
|---|---|---|
| `task_types` | non-empty list of str | the server wire `task_type` values (§2) this model accepts *for clip inputs*, sent verbatim. An entry outside §2 is a defect; a value the served model does not implement is caught by the server (HTTP 400, §2). |

### 1.2 Registry placement — same pattern, one new table

The per-model registry lives in
`install/hscc-plugins/video_gen/openai_compat/__init__.py` and resolves the
configured model: `_base_capabilities()` → per-model overlay → operator
`video_gen.openai_compat.models.<id>.capabilities` override (later wins; PR #1127
shape). PR #1128 (reviewed) restates the per-model presets as a frozen
`ModelCapabilities` dataclass keyed by the configured model id, whose merge
machinery coerces **int/bool fields only**.

Contract decision (binding for the implementation card): the `video_input` spec
is a **dict-valued entry and therefore NOT a field of `ModelCapabilities`**.
It lives in a sibling table keyed exactly like `_MODEL_CAPS`:

```
_VIDEO_INPUT_SPECS: Dict[str, Dict[str, Any]] = {
    # configured model id -> the flat `video_input` spec dict (§1.1), or absent = not taken
}
```

`model_capabilities()` merges it into the returned surface as the flat key
`"video_input"` (base has no such key; the config override may add or replace a
whole spec dict). The tool gates on the flat key, so the nesting exists only in
the registry, never on the wire or in `capabilities()` output.

### 1.3 Declared fleet entries (today)

| model family | `video_input` entry | basis |
|---|---|---|
| `MiniMax-H3` | `{"params": ["duration", "resolution", "negative_prompt", "seed"], "resolutions": [...], "note": "edit/restyle a source clip", "task_types": ["V2V"]}` | ref2va is the one **documented** V2V use case (addendum §2); `resolutions` pinned by the implementation PR against the 768p-short-edge row, under the addendum §5 UNVERIFIED flags until a GB10 smoke lifts them. `aspect_ratio` is **out of `params`** per the companion rule below — the server's tier×AR table has no documented row yet, so no `aspect_ratios` list is backable. `audio`/`upscale` stay out of `params` until MEDIA-09d wires them. |
| `Wan2.2-*` | none | no V2V task/checkpoint (addendum §2). |
| `LTX-2.5` | none | V2V is ✗ on both servers (addendum §2). |

**Companion rule (binding):** a spec whose `params` contains `aspect_ratio`
MUST carry a non-empty `aspect_ratios` list. `_media_parameters` gates the
value as `choices = list(spec.get("aspect_ratios") or ())` — with the list
missing or empty it refuses **every** aspect_ratio (`aspect_ratio must be one
of ⟨empty⟩ …`), while the `params` list has already advertised the param on
the op description line. Declaring the param without the list therefore ships
an advertised-and-refused control. Restoring `aspect_ratio` to MiniMax-H3
means landing a documented tier×AR row and enumerating it as `aspect_ratios`
in the same entry (config-override expressible, same unblocking path as §4).

A fleet with zero declared `video_input` entries is a legal steady state: the
tool refuses clip edits with the core message pointing at `hermes tools` →
Video Generation. Nothing may be advertised that cannot be pointed at a
server-doc row (MEDIA-09a's rule).

## 2. `task_type` enum — wire values

`task_type` is a top-level request field of `POST /v1/videos` (JSON key, or
multipart form field). The server parses it through
`ModelTaskType.parse(value)`: the string is `strip().upper()`-ed and looked up by
**enum name**, so the accepted spellings are case-tolerant, but the canonical —
and only spellings this provider may ever emit — are the enum names, **verbatim
uppercase**. An unknown value raises `Unknown task_type '<v>'; choose from [...]`
and surfaces as HTTP 400.

Full server enum (video members shown; image/mesh/action members exist there
too and are irrelevant to `/v1/videos` — an action-producing request is rejected
on this route outright):

| value | server semantics (verbatim comments where present) | video input | declared here |
|---|---|---|---|
| `T2V` | Text to Video | no | no (existing plugin default) |
| `I2V` | Image to Video | no (requires image) | no (existing `image_url` path) |
| `TI2V` | Text and Image to Video (image optional) | optional image | no |
| `S2V` | Speech and Image to Video | requires image + audio | no — the `audio_input` family, card c territory (§5 drift) |
| **`V2V`** | **Video to Video** — `requires_video_input()` is true; the request MUST carry a clip (§3) | **required** | **yes** |
| **`F2V`** | **Video-prefix-conditioned Video** — i.e. *extend*: `requires_video_input()` is true | **required** | **yes — enum + semantics only, never routed (§4)** |

Rules pinned for the implementation card:

- Send `task_type="V2V"` whenever the provider puts a clip field on the wire —
  do not rely on the server picking a task when omitted ("omitting lets the
  server pick when unambiguous" — a clip + prompt is exactly the ambiguous
  shape).
- Never send a value outside this table's spellings (no lowercase `v2v`/`f2v` on
  the wire; the addendum prose uses them as shorthand, the wire names do not).
- `F2V` is declared for completeness but **must not be reachable** from any tool
  call today: no shipped pipeline implements it (addendum §5.7; closest
  model-native is LongCat-Video, MIT, no server integration). Because today's
  only `video_input` entry carries `task_types: ["V2V"]` (§1.3), an extend
  request cannot be expressed — that is the guard, not an if-branch to invent.
- MiniMax-H3's deployment-level names — `--model-variant fl2va`/`ref2va`, task
  ids `t2va`/`fl2va`/`ref2va` — are **not** `task_type` wire values; they select
  the served variant at server start. Whether a ref2va variant additionally
  demands a variant-specific `task_type` value is UNVERIFIED upstream (read
  first-hand only to the level above); the implementation PR pins it with a
  live wire check before flipping any gate.

## 3. Tool input → wire field mapping

Hermes tool (`video_generate`) accepts, when a `video_input` spec is declared:

- `video_url` — "Source clip to edit: an HTTPS URL, a local file path, or the
  `video` of an earlier video_generate result (then also pass its `request_id`
  as `source_request_id`)."
- `source_request_id` — "`request_id` of the earlier video_generate result whose
  `video` you pass as `video_url` (proves the clip is yours on the managed
  route). Omit for other clips."

Core (`check_media_request`) already validates before the provider is called:
non-empty strings, `source_request_id` only with `video_url`, mutual exclusion
with `image_url` / `reference_*_urls` / `end_image_url` / `camera_motion`, and
the §1.1 `params` / `resolutions` gates. The provider re-validates nothing —
it routes:

| tool `video_url` value shape | server field | transport |
|---|---|---|
| `http://` / `https://` URL | `video_url` | JSON body (or multipart form field). Note the server's JSON branch copies `video_url` → `video_path`; the plugin sets `video_url` and lets the server do that. |
| upload bytes / `data:video/...` URL | `video_reference` | multipart file part named `video_reference`. |
| local file path | read bytes → `video_reference` | same multipart part. A local *path* is only meaningful as an upload: `video_path` means a path **on the serving node** and a Hermes-side path never is one. Reserve `video_path` — the plugin does not send it. |
| prior `video_generate` result's `video` (its own value is an HTTP URL or absolute local path, per the tool contract) | falls into the row above that matches its shape | plus the provenance handling below. |

`task_type`: `"V2V"` in every row above.

**`source_request_id` is not a server wire field.** Verified against the cited
`video_api.py`: `create_video` exposes no such form field and
`VideoGenerationsRequest` no such key; sending it as an unknown JSON field risks
a 400 for nothing. It is consumed client-side — it exists so a managed route
(the fleet media proxy) can check the clip actually came from a job this fleet
served. Implementation card t_53172652's note "pass `source_request_id` through
so the server can resolve the prior generation context" is **superseded by this
section**: resolve/verify at the tool + route boundary, then send only the
resolved clip via the table above. If a future server build adds a first-class
provenance field, that is a new contract change, not a re-reading of this one.

Server-side precedence, for context only — the implementation must not depend
on it and always names exactly one explicit field. Re-read of `create_video`
(main, 2026-12-27) shows the clip is resolved **per transport**, not as one
chain:

- **multipart** — `video_reference` (uploaded file, saved to disk) is checked
  **first**; otherwise `video_path`, otherwise `video_url` (`elif video_path
  or video_url`); then a *video-looking* `input_reference` (uploaded); then a
  *video-looking* `reference_url`. Whatever wins is set as the request's
  `video_path`.
- **JSON** — there is **no `video_reference` term at all** (it is an upload
  part): an explicit `video_path` wins; a set `video_url` is copied into
  `video_path` only when that is still unset; a *video-looking*
  `reference_url` or `input_reference` fills `video_path` only when still
  unset. `_resolve_video_path` then reads `video_path` first, with a
  `video_url` fallback.

*Video-looking* means extension/data-URI sniffing over `.avi .gif .m4v .mkv
.mov .mp4 .mpeg .mpg .webm`. Sniffing is why a mis-specified request can
half-work — a contract violation we refuse to lean on.

Failure contract (mirrors the implementation card's guard): if a clip was
requested but neither branch above yields a usable `video_url` string or
readable bytes (unreadable path, empty upload), the provider returns
`error_response(error_type="invalid_request")` — it never degrades to a silent
T2V. A `task_type` outside §2 is impossible by construction if the §1.3 table is
the only source; if config injects one, refuse it.

## 4. `f2v` / extend — tracked, not shipped

The enum member and semantics are server truth (§2); the *request path* is not:
no shipped pipeline implements `F2V` (addendum §5.7 — task enum documented,
implementing pipelines not found in the browsed video cookbooks; exhaustive
absence not proven). Discovery-first is the unblocking condition:
`GET /v1/models` reports `task_type` / `supported_task_types` per served model,
so the day a served model lists `F2V`, the §1.3 entry gains it via
`task_types` (config override can already express that without code). Nothing
else in this contract changes when extend ships.

## 5. Licence constraint (blocking, not cosmetic)

The **only documented V2V use case** across the fleet's servers is
**MiniMax-H3 `ref2va`** ("Video-to-video (V2V) is a supported ref2va use case",
addendum §2). Its licence — **MiniMax H3 Community License** (gated HF repo) —
grants use **worldwide EXCEPT the EU, UK, South Korea and the US**, requires a
separate written authorisation above $20 M/yr revenue, and requires commercial
UIs to display "MiniMax H3". For an EU-established operating entity this is a
licensing blocker, not a deployment question — the same conclusion as the
addendum's honest-answer section: on licences that survive legal review with
zero conditions (Wan2.2, Apache 2.0) **V2V is not available at all today**.
The capability spec being declarative is the mitigation: no code path is
enabled by declaring an entry we cannot legally serve.

**Upstream drift recorded while verifying §2** (for MEDIA-09c, no card change):
addendum §3 says "audio_url … no first-class server field found" — the current
server enum has `S2V` (Speech and Image to Video, `requires_audio_input`) and
`create_video` carries a first-class multipart `audio_reference` part (forwarded
only when the model declares `audio_path`). Audio-driven avatars are therefore
closer than the addendum recorded; 09c re-reads its own card, this spec does
not pre-empt it.

## 6. Evidence map

| claim | evidence |
|---|---|
| enum names/semantics/case rule/400 text | sgl-project/sglang main `python/sglang/multimodal_gen/configs/task_type.py` (`ModelTaskType`, `parse`, `requires_video_input`) |
| wire field names `video_reference`/`video_url`/`video_path`/`task_type`; no `source_request_id`; per-transport clip precedence (multipart `video_reference` first, else `video_path`/`video_url`; JSON `video_path` → `video_url` fallback, no `video_reference` term); extension sniff list | sgl-project/sglang main `python/sglang/multimodal_gen/runtime/entrypoints/openai/video_api.py` (`create_video` signature + multipart branch, `_is_probably_video_source`, `_resolve_video_path`, JSON-branch `video_url`→`video_path` copy) |
| `video_input` gating key + the **complete** spec-dict key set of the §1.1 table, validation rules, exclusives + the `reference_keys` exception grant | constants `MEDIA_INPUTS`/`MEDIA_TUNABLES`/`MEDIA_EXCLUSIVE`: hermes-agent 1.0.7+170-canary `agent/video_gen_provider.py`; spec-key consumption (`aspect_ratios`, duration bounds, `accepts_model_options`, `reference_keys`, `operations.default_resolution`): v1.1.1+canary same file (`check_media_request`, `_media_parameters`) + `tools/video_generation_tool.py` (`_MEDIA_PARAMS`, `_media_input_schema`, `_widen_resolution_for_media`) |
| no min/max duration (ruling Q5), job-store/poll facts | `docs/design/media-serving.md` §2/§8; plugin `capabilities()`/`generate()` docstrings on `origin/main` |
| registry shapes (family-dict vs `ModelCapabilities` dataclass), config override path | PR #1127 (`feat/t_cad5684e-per-model-caps`), PR #1128 (`wt/t_192df7a6`) of this repo |
| MiniMax-H3 V2V/`ref2va` row, territory block, LongCat/Helios notes, F2V absence | `docs/design/media-serving-support-matrix.md`, MEDIA 09 addendum §1/§2/§4/§5 |

## 7. Full request-field map at the PINNED server image (media-combine)

§3 mapped the clip fields only, from `sgl` main. This section is the complete
map for EVERY field the `openai_compat` plugin can put on the wire, read
first-hand at the image the media recipes pin — all five
`hscc-cluster/recipes/media/*.yaml` carry
`container: lmsysorg/sglang@sha256:e3a4f060…4a1ae`
(tag spelling `lmsysorg/sglang:v0.5.22-cu130`). File:line below are that tag:

- request fields: `python/sglang/multimodal_gen/runtime/entrypoints/openai/protocol.py:120-169`
  (`VideoGenerationsRequest`, `extra="allow"` — unknown keys are ACCEPTED SILENTLY)
- multipart signature + folds: `python/sglang/multimodal_gen/runtime/entrypoints/openai/video_api.py:474-508`
  (`create_video` Form params), `:591-599` (`form_value` extra fold),
  `:690-704` (JSON `extra_json` flatten; `video_url`→`video_path` copy)
- task enum/parse: `python/sglang/multimodal_gen/configs/task_type.py:23-36`
  (members), `:40-48` (`parse`, 400 text via video_api.py:752-757)

| plugin sends (transport) | server reads at v0.5.22 | file:line | verdict |
|---|---|---|---|
| `prompt` (JSON + multipart) | required str field | protocol.py:123; video_api.py:475 | supported |
| `model` (JSON + multipart) | Optional[str] field | protocol.py:132; video_api.py:476 | supported |
| `seconds` (JSON + multipart; plugin stringifies `duration`) | Optional[int]=4 | protocol.py:135; video_api.py:487 | supported |
| `size` `WxH` (JSON + multipart) | Optional[str]="" | protocol.py:136; video_api.py:488 | supported |
| `negative_prompt` (extra_body→top-level JSON; multipart form field) | Optional[str] | protocol.py:150; video_api.py:500 | supported |
| `seed` (extra_body / form) | Optional[int\|List[int]] | protocol.py:139; video_api.py:493 | supported |
| `reference_url` (JSON extra_body / multipart Form — first frame URL) | Optional[str] | protocol.py:126; video_api.py:480 | supported |
| `input_reference` (multipart file part — first frame bytes) | UploadFile File(None) | video_api.py:479 | supported |
| `video_url` (JSON extra_body / multipart Form — clip URL) | Optional[str]; JSON branch copies to `video_path` when absent | protocol.py:128; video_api.py:482, :699-700 | supported |
| `video_reference` (multipart file part — clip bytes) | UploadFile File(None), checked FIRST in the multipart branch | video_api.py:481, :559-566 | supported |
| `task_type` (extra_body / form; only `V2V`, or a single-valued config entry `F2V`) | parsed `strip().upper()` by ENUM NAME; unknown → 400 | task_type.py:40-48; video_api.py:752-757 | supported (enum members only) |
| `task_type="fl2va"` + `last_frame_url` (A-lane keyframe pair) | **NOT a member / NOT a field at this image** — `ModelTaskType.parse("fl2va")` raises → the server's own 400 `Unknown task_type 'fl2va'` at submit; `last_frame_url` would land in extra="allow" and be ignored | task_type.py:23-36 (absence); protocol.py:120-169 (absence) | **NOT SUPPORTED at the pin** — emitted only as the pair, never orphaned; the 400 is immediate, never a silent drop. The task + field exist upstream of this tag; re-check on the next recipe bump |
| `audio` (tool param) | no `audio` field exists | protocol.py:120-169 (absence) | never sent; `supports_audio` is a capability declaration only (no client route yet) |
| upscale flags | server HAS `enable_upscaling`/`upscaling_model_path`/`upscaling_scale` | protocol.py:160-162 | server-supported, client does not send (MEDIA-09d will wire `supports_upscale` to these fields) |
| `source_request_id` (tool input) | no such field | protocol.py:120-169 (absence) | consumed at the tool boundary, never sent (§3) |

Law (card): a field the server does not read is removed or marked not
supported — never sent silently. Two enforcement points:
1. `last_frame_url` is emitted ONLY together with `task_type="fl2va"` — a
   request that would carry an orphan `last_frame_url` cannot be built
   (`_task_type_for` is the single emitter; fl2va is the only path that
   sets it).
2. The test fake (`hscc-bootstrap/tests/_video_plugin_harness.py`) embeds
   this exact field/enum map and 400s any JSON key, form field, or task
   outside it — stricter than the real server on purpose, so a test that
   invents a wire field dies in CI instead of shipping a silently-ignored
   input onto a unit.
