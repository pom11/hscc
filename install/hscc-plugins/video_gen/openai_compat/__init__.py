"""OpenAI-compatible video generation backend (HSCC fleet).

Services the fleet's media path: the LiteLLM proxy at ``:4000`` fronts SGLang
Diffusion units, which natively implement the OpenAI async video surface
(M0 design ``docs/design/media-serving.md`` §2: ``POST /v1/videos`` -> poll
``GET /v1/videos/{id}`` -> ``GET /v1/videos/{id}/content``). Selection:
``video_gen.provider: openai_compat`` in config.yaml.

Endpoint: ``HSCC_VIDEO_BASE_URL`` env -> ``video_gen.openai_compat.base_url``
config -> ``http://localhost:4000/v1`` (the proxy, never a node address —
media-serving.md §7). Key: env named by ``video_gen.openai_compat.api_key_env``
-> ``HSCC_PROXY_API_KEY`` -> ``OPENAI_API_KEY`` (the proxy's bearer master key).
Model: ``video_gen.model`` -> ``video_gen.openai_compat.model`` -> the ruled
first-tier video alias (media-serving.md §8 Q1: ``Wan2.2-T2V-A14B``).

Operator ruling Q5 (2026-10-30) binds this provider: NO client-side deadline
and NO size/seconds caps — poll until the job reaches a terminal status, with
one sane pacing rule: ~5 s between polls (``poll_interval_s`` config /
``HSCC_VIDEO_POLL_INTERVAL_S`` env). The server is the authority on what a
model supports; a rejected size/seconds comes back as the server's own 400.

A 404 on poll is final, not transient: video job stores are process-local
(media-serving.md §2 sticky-job rule) and a 404 means the accepting unit
restarted and the job is gone — the client must re-submit, so we fail fast
with ``job_failed`` rather than poll a ghost forever.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin

from agent.video_gen_provider import (
    COMMON_ASPECT_RATIOS,
    VideoGenProvider,
    error_response,
    save_bytes_video,
    save_url_video,
    success_response,
)
from agent.secret_scope import get_secret_str

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "http://localhost:4000/v1"
DEFAULT_MODEL = "Wan2.2-T2V-A14B"
DEFAULT_POLL_INTERVAL_S = 5.0  # ruling Q5: pacing only, never a deadline

ENV_BASE_URL = "HSCC_VIDEO_BASE_URL"
ENV_API_KEY = "HSCC_PROXY_API_KEY"
ENV_KEY_ENV = "HSCC_PROXY_API_KEY_ENV"  # names another env var holding the key
ENV_POLL_INTERVAL_S = "HSCC_VIDEO_POLL_INTERVAL_S"

# Terminal job statuses. "completed"/"succeeded" are the good ones (SGLang
# uses "completed"; accept the DeepInfra-family synonym), the rest fail.
_TERMINAL = frozenset({"completed", "succeeded", "failed", "error", "cancelled", "canceled", "expired"})
_OK = frozenset({"completed", "succeeded"})

# Tier x aspect-ratio -> OpenAI-style "WxH" request size. These are REQUEST
# DEFAULTS, not ceilings (ruling Q5): an unmapped tier sends no size at all and
# the server applies its own default; a size the model does not support comes
# back as the server's 400. Heights match the COMMON_RESOLUTIONS tiers.
_HEIGHT = {"480p": 480, "540p": 540, "720p": 720, "768p": 768, "1080p": 1080}
_AR = {
    "16:9": (16, 9), "9:16": (9, 16), "1:1": (1, 1), "4:3": (4, 3), "3:4": (3, 4),
    "3:2": (3, 2), "2:3": (2, 3), "21:9": (21, 9),
}

# ── Per-model capabilities (t_cad5684e; MEDIA-09a–c extend _MODEL_CAPS, same shape) ──
#
# One global capabilities() cannot describe a fleet where Wan2.2 (silent) and
# MiniMax-H3 (muxes native audio into the MP4 by default) share this provider
# (media-serving-support-matrix.md addendum §4). Shared structure:
#   _base_capabilities()  — what every model of this server family shares,
#   _MODEL_CAPS           — per-model-family overrides, keyed by normalized id prefix,
#   config override       — video_gen.openai_compat.models.<id>.capabilities, the
#                           operator escape hatch for served alias names.
# An unknown family gets the base only: we advertise nothing we cannot point at a
# server-doc row for (addendum §2). NO min_duration/max_duration and no
# size/seconds/deadline caps anywhere in this table — ruling Q5 (media-serving.md §8).
#
# supports_upscale evidence: the addendum §1 lists `enable_upscaling(_model_path/
# _scale)` among the GENERAL ``POST /v1/videos`` input fields (the model-specific
# set forwarded only-when-declared is spelled out separately there), so the
# endpoint exposes it for every video model we serve — all three §2 shortlist
# families advertise True.
#
# supports_fl2va evidence (t_e1730d06, matrix §4): FLF2V (first+last frame) is
# served TODAY by MiniMax-H3 only, as its ``fl2va`` task (first/last/both
# keyframes, matrix §2 row). Wan2.2 "no FLF2V"; LTX-2.5 upstream-only (✗
# server-side). Base default is False — nothing is granted without a ✅ row.
# Honouring it (t_048064f7, MEDIA-09a): a non-null ``end_image_url`` on a model
# whose model_capabilities() says supports_fl2va goes out as
# ``task_type=fl2va`` + ``last_frame_url`` through extra_body (the only route
# the openai SDK videos.create leaves for extension fields — top-level
# ``reference_url``/``task_type`` kwargs are TypeErrors on 2.54.0, so even the
# existing first-frame ``reference_url`` now rides extra_body; same top-level
# body keys either way). The end frame must be an http(s) URL — the SDK's
# single file part (``input_reference``) is taken by the first frame, so a
# data:/local end frame is REFUSED with the fix, never silently dropped. Any
# non-fl2va model is REFUSED with a descriptive error too. Per ruling Q5 the
# server stays the authority: a model that stops serving the task answers with
# its 400.
# ``supports_end_image`` is mirrored from supports_fl2va so core's
# video_generate schema exposes (and its pre-flight gate judges) the parameter
# consistently — model_capabilities() remains the source of truth the request
# honours.
# Licence note (not a code gate, deployment concern): the MiniMax H3 grant is
# worldwide EXCEPT EU/UK/KR/US + attribution >$20M/yr — an off-limits operator
# denies it per served id via the config override below, and the request-time
# capability check makes that denial effective for fl2va jobs too.
_RESOLUTIONS = ["480p", "540p", "720p", "768p", "1080p"]

_MODEL_CAPS: Dict[str, Dict[str, Any]] = {
    # Key = normalized family prefix (``_normalize_model``). Field names are
    # wire/tool keys: the ``video_generate`` tool gates the
    # ``reference_*_urls`` lists on the ``max_reference_*`` keys of
    # ``capabilities()`` (its ``_REFERENCE_ARGS`` table — ``..._audios`` is
    # PLURAL there; a singular key reads as "not advertised"). Counts trace
    # to docs/design/media-serving-support-matrix.md (MEDIA 09 addendum) and
    # stay under its §5 UNVERIFIED flags until a GB10 smoke lifts them.
    # First-tier default: text-to-video only, no reference inputs.
    "wan2.2": {"supports_upscale": True},
    "ltx2.5": {"supports_audio": True, "supports_upscale": True},
    # MiniMax-H3 ref2va/fl2va family (addendum §2 row + §4 card c): ref2va
    # takes image/video/audio references (V2V is a documented ref2va use
    # case); fl2va accepts first, last or BOTH keyframes -> 2 image slots.
    # 1 video / 1 audio: larger envelopes are undocumented upstream.
    # ``conditions_task`` declares the MULTI-REFERENCE wire route (t_69b3aa69,
    # MEDIA-09c): refs beyond a single image ship as the model-specific
    # ``conditions`` list + ``task`` pair through extra_body — the two fields
    # the SGLang server forwards to the H3 pipeline (they are NOT fields of
    # the generic v0.5.22 request, which is why the fake server gates them
    # exactly like the fl2va pair). Only a family with a documented ref2va
    # shape may carry it; an operator override may set it per served id, but
    # raising max_reference_* WITHOUT it produces a descriptive refusal,
    # never a guessed payload.
    "minimaxh3": {
        "supports_audio": True, "supports_upscale": True, "supports_fl2va": True,
        "max_reference_images": 2, "max_reference_videos": 1,
        "max_reference_audios": 1,
        "conditions_task": "ref2va",
        # Clip-edit door (was the separate ``_VIDEO_INPUT_SPECS`` table in
        # stack B; folded here so ONE table answers every per-model question
        # — media-combine card). Shape per spec §1.2: flat dict, surfaced
        # under the flat ``video_input`` capability key when present.
        # ``params``/``resolutions`` pin the addendum's only row (768p short
        # edge); no min/max_duration per ruling Q5 (the server clamps 4-15 s
        # itself). ``aspect_ratio`` stays OUT of ``params`` — no tier x ratio
        # row is documented, and declaring it without an ``aspect_ratios``
        # list ships an advertised-and-refused control (spec §1.3 companion
        # rule). Licence note: the MiniMax H3 Community License is
        # territory-gated (spec §5) — declaring a door is a registry fact,
        # never a deployment decision.
        "video_input": {
            "params": ["duration", "resolution", "negative_prompt", "seed"],
            "resolutions": ["768p"],
            "note": "edit/restyle a source clip",
            "task_types": ["V2V"],
        },
    },
}


def _base_capabilities() -> Dict[str, Any]:
    """Fresh dict every call — callers may mutate what they get (core and the
    09a–c overlays do), so nothing here may be a shared mutable."""
    return {
        "modalities": ["text", "image"],
        "aspect_ratios": list(COMMON_ASPECT_RATIOS),
        "resolutions": list(_RESOLUTIONS),
        "supports_audio": False,
        "supports_negative_prompt": True,
        "supports_seed": True,
        "supports_upscale": False,
        "supports_fl2va": False,
        "supports_keyframes": False,
        "max_reference_images": 0,
        "max_reference_videos": 0,
        "max_reference_audios": 0,
    }


def _normalize_model(model_id: Any) -> str:
    """``MiniMax-H3`` / ``minimax_h3`` -> ``minimakh3`` (keep dots for versions)."""
    return re.sub(r"[^a-z0-9.]+", "", str(model_id or "").lower())


def _family_overlay(model_id: Any) -> Dict[str, Any]:
    """_MODEL_CAPS entry whose normalized key prefixes the normalized id, else ``{}``."""
    s = _normalize_model(model_id)
    for family, overlay in _MODEL_CAPS.items():
        if s.startswith(family):
            out = dict(overlay)
            # The one nested value in the table — copy it so a caller that
            # mutates its capabilities view can never reach the table.
            if isinstance(out.get("video_input"), dict):
                out["video_input"] = dict(out["video_input"])
            return out
    return {}


def _config_model_overlay(model_id: str) -> Dict[str, Any]:
    """Operator per-model override, ``video_gen.openai_compat.models.<id>.capabilities``.

    Exact served-id match first; then a config key that matches the id's family
    (so ``ltx2.5:`` in config covers ``ltx2.5-prod`` served aliases).
    """
    models = _config_block().get("models")
    if not isinstance(models, dict):
        return {}
    entry = models.get(model_id)
    if not isinstance(entry, dict):
        s = _normalize_model(model_id)
        for key, val in models.items():
            norm = _normalize_model(key)
            if isinstance(val, dict) and norm and s.startswith(norm):
                entry = val
                break
    if isinstance(entry, dict):
        caps = entry.get("capabilities")
        if isinstance(caps, dict):
            out = dict(caps)
            # Reference-count keys gate a refusal — a negative ceiling would
            # invert the gate, so clamps apply to config too (B-lane law).
            for key in ("max_reference_images", "max_reference_videos",
                        "max_reference_audios"):
                if key in out:
                    try:
                        out[key] = max(0, int(str(out[key]).strip()))
                    except (TypeError, ValueError):
                        logger.debug(
                            "video_gen.openai_compat: ignoring unusable %s=%r",
                            key, out[key])
                        del out[key]
            return out
    return {}


# ── fl2va proof gate (t_56a587d0): believed vs PROVEN ────────────────────────
# The ``_MODEL_CAPS`` row above records what server docs SAY (believed). A
# last-frame request on a believed model is therefore REFUSED at the moment of
# USE until the operator either
#   (a) grants the capability explicitly in config —
#       video_gen.openai_compat.models.<id>.capabilities.supports_fl2va: true —
#       an explicit grant is an operator ACT and needs no proof appended, or
#   (b) records a passing GB10 smoke: scripts/gb10_fl2va_smoke.py fires the
#       real first+last keyframe request and writes a ``status: "pass"``
#       record to ``~/.hscc/video_gen_fl2va_smoke.json``, unlocking the model.
# Deliberately NOT an install- or release-time gate (the closed PR 1140):
# a refused feature at use costs one call and says so; a gated install costs
# every user an update. The record lives at the ``.hscc`` ROOT, not in
# ``state/`` — a one-shot record is not a daemon stream and must never
# inherit verify's freshness verdict.
# These constants are a DELIBERATE copy of ``hscc-bootstrap/fl2va_smoke.py``
# — this payload deploys standalone and never imports repo modules; the two
# files are pinned together by tests/test_fl2va_smoke.py.
_FL2VA_SMOKE_FILE = "video_gen_fl2va_smoke.json"


def _fl2va_smoke_records_path() -> str:
    """``~/.hscc/video_gen_fl2va_smoke.json`` — one full-string
    ``expanduser``, the shape every relocated-HOME reader needs."""
    return os.path.expanduser(os.path.join("~", ".hscc", _FL2VA_SMOKE_FILE))


def _fl2va_smoke_unlocks(model_id: str) -> bool:
    """True iff the local smoke records hold ``status: "pass"`` for this
    model (normalized). Missing/unreadable/malformed => False: the gate
    fail-closes at USE (one more refused call), never opens on noise."""
    path = _fl2va_smoke_records_path()
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except (OSError, ValueError):  # unreadable is not a pass
        logger.debug("openai_compat: fl2va smoke records unreadable at %s", path)
        return False
    smokes = doc.get("smokes") if isinstance(doc, dict) else None
    if not isinstance(smokes, list):
        return False
    norm = _normalize_model(model_id)
    for rec in smokes:
        if (isinstance(rec, dict)
                and str(rec.get("status", "")).lower() == "pass"
                and _normalize_model(rec.get("model", "")) == norm):
            return True
    return False


def _fl2va_explicitly_granted(model_id: str) -> bool:
    """True only when the OPERATOR's own config sets ``supports_fl2va``
    truthy for this served id — as opposed to the shipped table granting it.
    ``model_capabilities`` merges config last, so an explicit False is
    already refused upstream; here only an explicit True unlocks."""
    return bool(_config_model_overlay(model_id).get("supports_fl2va"))

def _fl2va_unproven_refusal(model_id: str) -> Optional[tuple]:
    """Believed is not proven (t_56a587d0): a table row is server-doc belief.
    Refuse a last keyframe at USE until the operator granted it themselves or
    a passing GB10 smoke is recorded; nothing here touches install or release.
    Both routes that can carry a last keyframe ask here: the fl2va task and
    the ref2va conditions list (an end frame beside references)."""
    if _fl2va_explicitly_granted(model_id) or _fl2va_smoke_unlocks(model_id):
        return None
    return (
        f"fl2va (last keyframe) on '{model_id}' is believed (shipped capability table) but "
        "NOT PROVEN on this cluster, so it is refused at use. Prove it once: run "
        "`python3 scripts/gb10_fl2va_smoke.py --model <id> --base-url <serving-url> "
        "--end-image-url <url> --gb10-node-label <label>` against a node serving this model — "
        f"a passing run records to {_fl2va_smoke_records_path()} and unlocks it. "
        "Or allow it without a smoke: set "
        "video_gen.openai_compat.models.<id>.capabilities.supports_fl2va: true in config.yaml "
        "(the grant makes the request go out unproven — the operator carries what the smoke "
        "would have shown).",
        "not_implemented")


# ── Server tunables (t_5eac6299, MEDIA-09d) ──────────────────────────────────
# GENERAL ``POST /v1/videos`` input fields (media-serving-support-matrix.md §1),
# passed through VERBATIM in extra_body — the flattened top-level route every
# provider-extension field already takes (seed/negative_prompt/task_type).
# Ruling Q5: no client-side range check, clamp or coercion anywhere — an fps or
# frame count the model can't do comes back as the server's own 400.
# Each field is OPT-IN: an unset key is omitted entirely, so the server default
# stays authoritative (Q5 again — client defaults are defaults, not commands).
# Sources per field, tool arg > config > absent:
#   * the four general fields and the two upscale companions ride core's
#     generic ``model_options`` object — the one existing tool-arg route a
#     provider can widen without a core change (core validates NAMES against
#     capabilities()["model_options"], values are the provider's/server's word);
#   * ``enable_upscaling`` itself is core's existing named ``upscale`` boolean
#     (_CAPABILITY_PARAMS: advertised only when supports_upscale) — the arg
#     name is the tool's, the wire name is the server's, mapped 1:1 here;
#   * fleet defaults: ``video_gen.openai_compat.tunables.<wire field>``.
# Upscale gate (parent refactor t_cad5684e): the three ``enable_upscaling*``
# fields ride only with supports_upscale. Tool-requested without the gate is
# REFUSED (this provider never silently drops an explicit caller input, the
# ABC-contract rule ``_check_references`` cites); a CONFIG-only value without
# the gate is omitted with a debug log — an ambient fleet default must not
# fail every generation on a model that does not upscale.
_TUNABLE_GENERAL = ("fps", "num_frames", "x264_preset", "output_quality")
# Tool-side key -> WIRE name: the support-matrix §1 spells the family
# "enable_upscaling(_model_path/_scale)", but the pin's request model declares
# the switch as ``enable_upscaling`` and the companions WITHOUT the
# ``enable_`` prefix (protocol.py VideoGenerationsRequest; pinned by
# _video_plugin_harness._SERVER_JSON_FIELDS — a field the pin does not read
# may never be sent). The card's arg names are the tool/config keys.
_WIRE_NAME = {"enable_upscaling_model_path": "upscaling_model_path",
              "enable_upscaling_scale": "upscaling_scale"}
_TUNABLE_UPSCALE = ("enable_upscaling_model_path", "enable_upscaling_scale")
_UPSCALE_WIRE_FIELDS = ("enable_upscaling",) + _TUNABLE_UPSCALE
_ALL_TUNABLES = _TUNABLE_GENERAL + _UPSCALE_WIRE_FIELDS

# model_options surface advertised through capabilities(); descriptions carry
# the advanced-passthrough framing so the tool schema shows them as optional
# server tunables, not required model knobs.
_MODEL_OPTION_FIELDS = {
    "fps": {
        "type": "number",
        "description": ("Frames per second of the finished video. Advanced server tunable; "
                        "omit for the server default (typically 24)."),
    },
    "num_frames": {
        "type": "integer",
        "description": ("Exact frame count of the finished video — the server derives duration "
                        "from it. Advanced tunable; omit to let `duration`/the server decide."),
    },
    "x264_preset": {
        "type": "string",
        "description": ("x264 encoding preset for the output file (e.g. ultrafast, medium, slow). "
                        "Advanced tunable; omit for the server default."),
    },
    "output_quality": {
        "type": "number",
        "description": ("Encoding quality knob for the finished file. Advanced tunable; "
                        "omit for the server default."),
    },
    "enable_upscaling_model_path": {
        "type": "string",
        "description": ("Path ON THE SERVING NODE to a specific upscaler model, used with the "
                        "upscale pass. Advanced tunable; omit for the server default upscaler."),
    },
    "enable_upscaling_scale": {
        "type": "number",
        "description": ("Upscale factor of the upscaling pass (e.g. 2). Advanced tunable; "
                        "omit for the server default."),
    },
}


def _model_options_surface(supports_upscale: bool) -> Dict[str, Any]:
    """Advertised ``model_options`` property map; the upscale companions ride
    only with the capability (schema-side half of the gate — the request-side
    half is ``_wired_tunables``)."""
    surface = {k: dict(v) for k, v in _MODEL_OPTION_FIELDS.items()}
    if not supports_upscale:
        for key in _TUNABLE_UPSCALE:
            surface.pop(key, None)
    return surface


def _wired_tunables(tool_options: Any, upscale: Optional[bool],
                    supports_upscale: bool) -> "tuple[Dict[str, Any], Optional[str]]":
    """Resolve the outbound tunable fields for one job. Returns
    ``(wire_fields, refusal)`` — when ``refusal`` is not None the caller fails
    with ``invalid_request`` and sends nothing.

    Tool args (core's already-coerced ``upscale`` bool + the ``model_options``
    dict) beat config ``tunables`` entries beat absence, field by field.
    A None value is an absence in either source. Values cross verbatim — this
    function resolves WHICH fields are sent, never WHETHER a value is legal
    (ruling Q5: the server owns that).
    """
    options = tool_options if isinstance(tool_options, dict) else {}
    cfg = _config_block().get("tunables")
    cfg = cfg if isinstance(cfg, dict) else {}
    # Tool layer keyed by WIRE name (the tool-side name of enable_upscaling is
    # the named ``upscale`` arg, folded in here; companion keys are shared).
    tool: Dict[str, Any] = {}
    if upscale is not None:
        tool["enable_upscaling"] = upscale
    for key in _TUNABLE_GENERAL + _TUNABLE_UPSCALE:
        if options.get(key) is not None:
            tool[key] = options[key]
    wired: Dict[str, Any] = {}
    ungated: List[str] = []
    for key in _ALL_TUNABLES:
        if key in tool:
            source_value = tool[key]
            tool_requested = True
        elif cfg.get(key) is not None:
            source_value = cfg[key]
            tool_requested = False
        else:
            continue
        if key in _UPSCALE_WIRE_FIELDS and not supports_upscale:
            if tool_requested:
                ungated.append(key)
            else:
                logger.debug(
                    "openai_compat: tunables.%s left out — the resolved model does not "
                    "declare supports_upscale", key)
            continue
        wired[_WIRE_NAME.get(key, key)] = source_value
    if ungated:
        return wired, (
            f"{', '.join(ungated)} needs a model whose capabilities declare supports_upscale; "
            "this one does not. Leave the upscale option out, or point video_gen.model at an "
            "upscaling id (operators: grant/deny per served id via "
            "video_gen.openai_compat.models.<id>.capabilities.supports_upscale).")
    return wired, None


# ── video_input specs + task_type wire enum (t_53172652) ─────────────────────
# Contract: docs/design/video-input-capability-spec.md. The video_input spec
# lives IN the per-model family table above (ONE table of per-model
# capabilities, not two); the flat ``video_input`` dict in the capabilities
# surface is what the ``video_generate`` tool gates the ``video_url`` /
# ``source_request_id`` parameters on. ``task_type`` is a top-level
# ``POST /v1/videos`` field the server parses via ModelTaskType.parse
# (``strip().upper()``, looked up by ENUM NAME: v0.5.22 task_type.py:40-48),
# so the canonical spellings below are the only ones this provider may EVER
# emit — an unknown spelling is refused client-side, never guessed onto the
# wire. The names are exactly the enum members of the image the media
# recipes pin (lmsysorg/sglang:v0.5.22-cu130, task_type.py:23-36:
# T2V/I2V/TI2V/T2I/I2I/TI2I/I2M/VLA_ACTION/V2V/F2V; the video-side subset
# below). NOTE: ``FL2VA`` is NOT a member at the pinned build — see the
# fl2va evidence block above and the PR wire-table for the measured 400.
_VIDEO_TASK_TYPES = frozenset({"T2V", "I2V", "TI2V", "V2V", "F2V"})
# (``S2V`` is NOT a server enum member at the pinned v0.5.22 — task_type.py
# :23-36 — so the client never spells it: the set above is the exact
# video-side member list of the pinned image. An unknown spelling from a
# config-injected entry surfaces as HTTP 400 upstream; a lowercase guess is
# never sent (spec §2).)


def _clip_task_type(spec: Dict[str, Any]) -> str:
    """The ``task_type`` a clip edit sends, from ONE resolved ``video_input``
    spec. Raises ValueError (caller: ``invalid_request``) when the entry is
    missing, names more than one task (a tool call cannot disambiguate —
    and this data check, not an if-branch, is what keeps the declared-but
    unrouted ``F2V`` unreachable), or names a value outside the server enum:
    a config-injected spelling is refused, never lowercased or guessed
    (spec §2).
    """
    task_types = spec.get("task_types")
    if not isinstance(task_types, (list, tuple)) or not task_types:
        raise ValueError("video_input declares no task_types")
    if len(task_types) != 1:
        raise ValueError(
            f"video_input task_types {list(task_types)!r}: a clip edit cannot "
            "pick between them")
    task_type = task_types[0]
    if task_type not in _VIDEO_TASK_TYPES:
        raise ValueError(
            f"task_type {task_type!r} is not a declared server video task "
            f"(choose from {sorted(_VIDEO_TASK_TYPES)})")
    return task_type


def _clip_wire_fields(video_url: str) -> Dict[str, Any]:
    """Map the tool's ``video_url`` value onto EXACTLY ONE clip field
    (spec §3 — the server's per-transport sniffing precedence is never leaned
    on, so exactly one explicit field is always named):

    - ``http(s)://`` URL  -> ``{"video_url": url}``   (JSON body key; the
      server copies ``video_url`` into its ``video_path`` itself — this
      provider never sends ``video_path``, which means a path ON the
      serving node and a Hermes-side path never is one)
    - ``data:`` URL / local path -> ``{"video_reference": bytes}`` (a
      multipart file part named ``video_reference``; a local path is only
      meaningful as an upload)

    Raises ``ValueError`` (bad data URL, zero-byte clip) or ``OSError``
    (unreadable path) — the caller maps both to ``invalid_request``: a
    requested clip that resolves to nothing must never degrade into a
    silent T2V job.
    """
    if video_url.startswith(("http://", "https://")):
        return {"video_url": video_url}
    if video_url.startswith("data:"):
        _, _, b64 = video_url.partition(",")
        try:
            raw = base64.b64decode(b64)
        except (binascii.Error, ValueError) as exc:
            raise ValueError(f"video_url data URL is not valid base64: {exc}") from exc
    else:
        # local path (tool confinement can hand one over) — read, never send
        with open(video_url, "rb") as fh:
            raw = fh.read()
    if not raw:
        raise ValueError("video input resolved to zero bytes")
    return {"video_reference": raw}


def _size_for(resolution: Optional[str], aspect_ratio: Optional[str]) -> Optional[str]:
    """``WxH`` for a known tier+ratio; ``None`` (omit the field) when unknown."""
    if not resolution or resolution not in _HEIGHT or aspect_ratio not in _AR:
        return None
    h = _HEIGHT[resolution]
    w_num, w_den = _AR[aspect_ratio]
    w = round(h * w_num / w_den / 2) * 2  # even dimensions are what encoders want
    return f"{w}x{h}"


# ── multi-reference conditions route (t_69b3aa69, MEDIA-09c) ─────────────────
#
# Wire form (measured 2026-12-28 against
# docs.sglang.io/cookbook/diffusion/MiniMax/MiniMax-H3.md §2 task table + §4
# request examples): a ref2va request carries ``task: "ref2va"`` and a
# top-level ``conditions`` LIST of
#   {"type": "image" | "video" | "audio" | "video_audio",
#    "uri": <url>, "role": "reference" | "keyframe",
#    "frame_index": 0 | -1}                      # frame_index: keyframe only
# — NOT a ``{reference_images: [...], ...}`` dict; the decomposer shorthand
# on the card does not exist server-side, the docs list is law. Both fields
# are MINIMAX request fields, forwarded only when the active model declares
# them (matrix §1), and they are NOT the generic ``task_type`` enum — the
# 09a/09b task_type/last_frame_url emitters never co-fire with them.
#
# Transport (t_66a388b7): every §4 example is a JSON request —
# ``curl -X POST /v1/videos -H "Content-Type: application/json" -d
# '{"task": "ref2va", "conditions": [ … a real list … ]}'`` — so the pair
# ships as a JSON body through ``_create_json``, NOT through
# ``videos.create``: create() forces ``Content-Type: multipart/form-data``
# unconditionally (openai/resources/videos.py:122) and its encoder
# ``_serialize_multipartform`` explodes a list-of-objects into repeated
# ``conditions[][<key>]`` flat fields (measured on 2.54.0) — names the
# pinned server declares on no surface, so the pair would 400 before the
# H3 pipeline ever reads it. Scalars (seed, negative_prompt) survive
# either transport, which is why 09a/09b rode extra_body untouched.
# The docs are explicit that H3 does not lower the generic
# ``video_path``/``video_url``/``video_reference`` fields into reference
# conditions — the clip door and the conditions route are two different
# video doors, and combinations are refused client-side, not guessed.
# Keyframes: a hybrid ref2va request may also carry the ordered
# first/last keyframes ``fl2va`` takes — the legal frame-index sets are
# ``[0]``, ``[-1]``, ``[0, -1]`` — but must still contain at least one
# ``reference`` condition. This client ships the -1 keyframe (from
# ``end_image_url``) here; a first-frame keyframe alongside references
# stays refused, the reviewed 09 combination law stands.
_KEYFRAME_INDEX = -1  # end_image_url -> last keyframe (docs' [-1] set)


def _needs_conditions_route(image_refs: Any, video_refs: Any, audio_refs: Any) -> bool:
    """True when the reference lists carry more than a single image that
    would take the legacy first-frame slot — one lone image stays the
    legacy ``reference_url``/``input_reference`` path (unchanged)."""
    return bool(video_refs or audio_refs or len(image_refs or ()) > 1)


def _refuse_silent_drop(kwargs: Dict[str, Any]) -> Optional[tuple]:
    """Provider-side re-check of inputs the tool gates on capabilities we
    NEVER advertise — config can move between schema build and call, and an
    unknown kwarg must never ride into ``**kwargs`` and vanish (ABC
    contract). Both cards' texts are exact; the caller maps them to
    ``invalid_request``.
    """
    if kwargs.get("audio_url"):
        return ("audio_url: no audio_input spec: server field not yet defined "
                "(no first-class server field exists — matrix §3: the closest "
                "surface, Wan2.2-S2V, is offline-native, and LongCat-Avatar has "
                "no server). Leave audio_url out.", "invalid_request")
    if kwargs.get("camera_motion"):
        return ("camera_motion: no server-side parameter to wire (refuse-and-"
                "document per matrix §4 — MiniMax-H3 renders camera moves only "
                "as a LoRA plus a prompt prefix, no request field of any "
                "shortlist model was found). Leave camera_motion out.",
                "invalid_request")
    return None


def _upload_clip(client: Any, call_kwargs: Dict[str, Any], clip_bytes: bytes) -> Any:
    """Submit the one request shape ``videos.create`` cannot express: a clip
    FILE part. Measured on openai 2.54.0, create() takes exactly
    ``(prompt, input_reference, model, seconds, size, extra_headers,
    extra_query, extra_body, timeout)`` — a ``video_reference=`` kwarg is a
    TypeError, and the old code passed exactly that (t_d1e65628).

    The pinned server's multipart ``create_video`` signature DOES declare
    ``video_reference`` (video-input-capability-spec.md §3 /
    video_api.py:474-508), so the door is real and this mirrors the SDK's OWN
    create() POST instead of inventing a transport: same client (base_url,
    bearer key, keepalive http_client), same ``/videos`` path, the body fields
    as multipart form fields, the clip as a file part, and the same forced
    ``Content-Type: multipart/form-data`` that create() sets
    (openai/resources/videos.py:122) — that header is what switches
    _base_client's body into form fields. Extension fields (task_type et al.,
    otherwise an ``extra_body`` dict) merge into body: client.post has no
    extra_body option, and the flatten-top-level outcome is identical.

    A first-frame image travels as a second file part when the caller passed
    image bytes — the pinned create_video signature declares
    ``input_reference`` beside ``video_reference``.
    """
    from openai.types.video import Video

    body = {k: v for k, v in call_kwargs.items()
            if k not in ("extra_body", "input_reference")}
    body.update(call_kwargs.get("extra_body") or {})
    files: Dict[str, Any] = {"video_reference": ("clip.mp4", clip_bytes, "video/mp4")}
    if call_kwargs.get("input_reference") is not None:
        files["input_reference"] = ("reference.png",
                                    call_kwargs["input_reference"], "image/png")
    return client.post("/videos", cast_to=Video, body=body, files=files,
                       options={"headers": {"Content-Type": "multipart/form-data"}})


def _create_json(client: Any, call_kwargs: Dict[str, Any]) -> Any:
    """Submit the create the SDK's ``videos.create`` cannot *encode*: the
    MiniMax ``task``/``conditions`` pair, a list-of-objects the docs request
    as JSON (module header: every §4 example is
    ``-H "Content-Type: application/json"`` with a real conditions list).

    This is the inverse door of ``_upload_clip``: that one exists because
    create() has no parameter for a clip FILE; this one exists because
    create() has no non-multipart transport, and its multipart serializer
    ``_serialize_multipartform`` explodes a list-of-objects into repeated
    ``conditions[][type]``-style fields the pinned server reads nowhere
    (t_11753ae4, measured 400 on 2.54.0). Mirrors the SDK's OWN JSON
    branch instead of inventing one: ``client.post`` WITHOUT the forced
    multipart header leaves ``_base_client`` to send body as
    ``application/json`` verbatim — same client (base_url, bearer key,
    keepalive http_client), same ``/videos`` path, same ``cast_to=Video``.
    client.post has no extra_body option, so extra_body merges into body —
    the _upload_clip precedent, identical flatten-top-level outcome.

    No file part can ride a JSON body. ``input_reference`` here is
    unreachable — the 09 combination law refuses ``image_url`` beside any
    reference list, and this route fires only on the lists — so it raises
    (refuse, never drop, the ABC contract) rather than strip.
    """
    from openai.types.video import Video

    if call_kwargs.get("input_reference") is not None:
        raise ValueError("a JSON create carries no file part")
    body = {k: v for k, v in call_kwargs.items()
            if k not in ("extra_body", "input_reference")}
    body.update(call_kwargs.get("extra_body") or {})
    return client.post("/videos", cast_to=Video, body=body)


def _config_block() -> Dict[str, Any]:
    """``video_gen.openai_compat`` from config.yaml; ``{}`` on any failure."""
    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly()
        section = cfg.get("video_gen") if isinstance(cfg, dict) else None
        block = section.get("openai_compat") if isinstance(section, dict) else None
        return block if isinstance(block, dict) else {}
    except Exception as exc:  # noqa: BLE001 — config is best-effort, picker-safe
        logger.debug("Could not load video_gen.openai_compat config: %s", exc)
        return {}


def _first_secret(names: List[str]) -> str:
    """First non-empty value among env-var NAMES, through the profile secret
    scope (os.environ fallback when no scope/multiplexing — see agent.secret_scope)."""
    for name in names:
        if not name:
            continue
        try:
            val = get_secret_str(name).strip()
        except Exception:  # noqa: BLE001 — UnscopedSecretError etc. must not raise out of is_available()
            val = ""
        if val:
            return val
    return ""


class OpenAICompatVideoGenProvider(VideoGenProvider):
    """Video over any OpenAI-compatible ``/v1/videos`` server (fleet proxy)."""

    name = "openai_compat"
    display_name = "OpenAI-compatible video"

    # ---------------------------------------------------------------- config

    def _base_url(self) -> str:
        return (os.environ.get(ENV_BASE_URL, "").strip()
                or str(_config_block().get("base_url") or "").strip()
                or DEFAULT_BASE_URL).rstrip("/")

    def _api_key(self) -> str:
        named = (os.environ.get(ENV_KEY_ENV, "").strip()
                 or str(_config_block().get("api_key_env") or "").strip())
        return _first_secret([named, ENV_API_KEY, "OPENAI_API_KEY"])

    def _poll_interval(self) -> float:
        raw = os.environ.get(ENV_POLL_INTERVAL_S, "").strip() or _config_block().get("poll_interval_s", "")
        try:
            val = float(raw)
            return val if val > 0 else DEFAULT_POLL_INTERVAL_S
        except (TypeError, ValueError):
            return DEFAULT_POLL_INTERVAL_S

    def is_available(self) -> bool:
        """Cheap + offline (picker contract): a bearer key must exist; the base
        URL always has a value (proxy default)."""
        try:
            return bool(self._api_key())
        except Exception:  # noqa: BLE001 — is_available must never raise
            return False

    def list_models(self) -> List[Dict[str, Any]]:
        """Catalog from config only — the proxy's ``/v1/models`` is not
        media-filterable until the ``model_info.mode`` tag lands (M0 §3), so
        live discovery would list chat models here. The picker must stay
        offline anyway: a single configured entry, sent verbatim."""
        return [{"id": self._resolved_model(), "display": self._resolved_model()}]

    def _resolved_model(self) -> str:
        """The model this provider is configured to serve:
        ``video_gen.model`` -> ``video_gen.openai_compat.model`` -> the ruled
        first-tier default."""
        try:
            from hermes_cli.config import load_config_readonly

            cfg = load_config_readonly()
            section = cfg.get("video_gen") if isinstance(cfg, dict) else None
            top = section.get("model") if isinstance(section, dict) else None
        except Exception:  # noqa: BLE001
            top = None
        return (str(top).strip() if isinstance(top, str) else "") \
            or str(_config_block().get("model") or "").strip() or DEFAULT_MODEL

    # ------------------------------------------------- per-model capabilities

    def _resolve_video_input(self, model_id: str) -> Optional[Dict[str, Any]]:
        """Preset + ``models.<id>.video_input`` config override for one model
        id. The override ADDS or REPLACES the whole spec dict — a dict-valued
        entry is never field-merged (spec §1.2). ``None`` = no clip door
        (refuse-closed)."""
        spec = self.model_capabilities(model_id).get("video_input")
        models = _config_block().get("models")
        if isinstance(models, dict):
            entry = models.get(model_id)
            if isinstance(entry, dict) and isinstance(entry.get("video_input"), dict) \
                    and entry["video_input"]:
                spec = entry["video_input"]
        return dict(spec) if isinstance(spec, dict) and spec else None

    def model_capabilities(self, model_id: str) -> Dict[str, Any]:
        """Capabilities of ONE model: base -> ``_MODEL_CAPS`` family overlay ->
        operator config override (later wins). Pure per model_id — the entry
        point for every request-time gate (references, fl2va, clip). The flat
        ``video_input`` spec rides in the returned surface when that model has
        a clip door (spec §1.2 — flat out, nested only in the table).
        """
        caps = _base_capabilities()
        caps.update(_family_overlay(model_id))
        caps.update(_config_model_overlay(model_id))
        # Tool-surface mirror (t_048064f7): core's video_generate gates
        # end_image_url on supports_end_image; we honour it only where we
        # honour fl2va, so the two never disagree.
        caps["supports_end_image"] = bool(caps.get("supports_fl2va"))
        return caps

    def _active_model_id(self) -> str:
        """The model a call without an explicit ``model:`` targets — the same
        resolution ``generate()`` uses (``video_gen.model`` ->
        ``video_gen.openai_compat.model`` -> DEFAULT_MODEL)."""
        models = self.list_models()
        return models[0]["id"] if models else DEFAULT_MODEL

    def _task_type_for(self, model_id: str, *, has_clip: bool,
                       has_end_frame: bool) -> "str | tuple":
        """THE single decision point for ``task_type`` on the wire — clip
        edits (V2V) and keyframe edits (fl2va) route through here and ONLY
        here, so the two stacks cannot each invent a second spelling.

        Returns the task string, or ``(message, error_type)`` — the caller
        maps it straight onto ``fail()``:

        - clip + end frame: REFUSED. A clip edit takes its task from the
          model's declared ``video_input.task_types`` entry; no shipped entry
          names a task that ALSO consumes an end frame (the pinned v0.5.22
          server has no FL2VA member at all), so the combination is refused
          with the entry quoted rather than sending a guess.
        - clip alone: the declared entry, validated against the pinned
          server enum (``_clip_task_type``).
        - end frame alone: ``"fl2va"`` iff the model's capabilities grant
          ``supports_fl2va`` — the operator grant, never a guess.
        """
        if has_clip:
            clip_spec = self._resolve_video_input(model_id)
            if clip_spec is None:
                return (
                    f"video_url: the configured video model {model_id} declares no "
                    "video_input. Leave it out, or pick a model that edits clips in "
                    "`hermes tools` → Video Generation.", "invalid_request")
            if has_end_frame:
                return (
                    "end_image_url cannot be combined with video_url: a clip edit "
                    f"sends the model's declared video_input task only "
                    f"({clip_spec.get('task_types')!r}), and no such task consumes "
                    "an end frame. Send the last keyframe WITHOUT video_url for an "
                    "fl2va job, or the clip without end_image_url for a V2V edit.",
                    "invalid_request")
            try:
                # task_type from the declared entry ONLY; an entry outside
                # the enum or naming two tasks is refused before any read
                # (a bad config fails closed, never as a server-side 400).
                return _clip_task_type(clip_spec)
            except ValueError as exc:
                return (f"video input could not be routed: {exc}", "invalid_request")
        if has_end_frame:
            # fl2va (t_048064f7): judged against the resolved model's own
            # capabilities — never a silent drop. Config may move between the
            # tool's schema-build gate and this call, so re-check here.
            if not self.model_capabilities(model_id).get("supports_fl2va"):
                return (
                    f"end_image_url needs a model whose capabilities declare fl2va (served today by "
                    f"MiniMax-H3); resolved model '{model_id}' does not. Leave end_image_url out, or point "
                    "video_gen.model at an fl2va-capable id (operators: grant/deny per served id via "
                    "video_gen.openai_compat.models.<id>.capabilities.supports_fl2va).",
                    "invalid_request")
            # Believed is not proven (t_56a587d0): refuse at USE, see
            # _fl2va_unproven_refusal.
            unproven = _fl2va_unproven_refusal(model_id)
            if unproven is not None:
                return unproven
            return "fl2va"
        return ""

    def capabilities(self) -> Dict[str, Any]:
        """Capabilities of the CONFIGURED model — the surface the dynamic
        ``video_generate`` schema is built from (core reads no model argument,
        tools/video_generation_tool.py ``_build_dynamic_video_schema``), so the
        configured model is the only honest answer.
        No ``min_duration``/``max_duration`` keys on purpose: the dynamic
        ``video_generate`` schema only clamps duration when BOTH are present,
        and ruling Q5 forbids client-side length caps.

        Every per-model field — audio/upscale/fl2va flags, the
        ``max_reference_*`` counts (the tool's ``_REFERENCE_ARGS`` gate reads
        exactly these), and the flat ``video_input`` clip door — resolves
        PER MODEL through ``model_capabilities()``, never a global constant:
        one provider fronts models with different doors (Wan2.2 T2V takes no
        references, MiniMax-H3 ref2va takes all three kinds).
        The advertised ``model_options`` object (server tunables, t_5eac6299)
        is built from the SAME resolved surface: the upscale companions appear
        only when this model's supports_upscale is True, so core's name check
        refuses them per model without a second table anywhere."""
        try:
            caps = self.model_capabilities(self._active_model_id())
        except Exception:  # noqa: BLE001 — schema build must not die on config noise
            logger.debug("openai_compat: per-model capability resolution failed; "
                         "serving the base surface", exc_info=True)
            caps = _base_capabilities()
        caps["model_options"] = _model_options_surface(bool(caps.get("supports_upscale")))
        return caps

    def get_setup_schema(self) -> Dict[str, Any]:
        return {"name": self.display_name, "badge": "self-hosted",
                "tag": "Any OpenAI-compatible /v1/videos server — the HSCC proxy at :4000 (SGLang Diffusion)",
                "env_vars": [{"key": ENV_API_KEY, "prompt": "Proxy bearer key (LiteLLM master key)",
                              "url": "http://<mac-lan>:4000 — see docs/ops/hermes-media.md"}]}

    # ---------------------------------------------------------------- create

    def _reference_kwargs(self, image_url: Optional[str]) -> Dict[str, Any]:
        """Map ``image_url`` onto the wire form. http(s) -> ``reference_url``
        (server fetches it, media-serving.md §2 multipart/reference_url); a
        ``data:`` URL or a local path -> ``input_reference`` bytes (multipart)."""
        if not image_url:
            return {}
        if image_url.startswith("data:"):
            _, _, b64 = image_url.partition(",")
            try:
                return {"input_reference": base64.b64decode(b64)}
            except (binascii.Error, ValueError) as exc:
                raise ValueError(f"image_url data URL is not valid base64: {exc}") from exc
        if image_url.startswith(("http://", "https://")):
            return {"reference_url": image_url}
        # local path (tool confinement can hand one over)
        with open(image_url, "rb") as fh:
            return {"input_reference": fh.read()}

    def _check_references(
        self,
        model_id: str,
        image_url: Optional[str],
        image_refs: Any,
        video_refs: Any,
        audio_refs: Any,
        caps: Dict[str, Any],
    ) -> Optional[tuple]:
        """Provider-side re-check of the tool's gate for the reference lists —
        the tool refuses on the SAME per-model fields (its ``_REFERENCE_ARGS``
        table reads what our ``capabilities()`` declares), but config can move
        between schema build and call, and this provider must never silently
        drop a reference it was handed (ABC contract). Returns
        ``(message, error_type)`` or None when everything can be honoured.

        Counts only — mapping is real since t_69b3aa69: what a model
        ADVERTISES (the ceilings above) is what this client can now put on
        the wire, single images via the first-frame slot and everything
        beyond via ``_build_reference_conditions``. The old ``mapped``
        ladder and its ``not_implemented`` follow-up messages retired with
        the truncation it apologised for.
        """
        checks = (
            ("reference_image_urls", image_refs,
             int(caps.get("max_reference_images", 0) or 0)),
            ("reference_video_urls", video_refs,
             int(caps.get("max_reference_videos", 0) or 0)),
            ("reference_audio_urls", audio_refs,
             int(caps.get("max_reference_audios", 0) or 0)),
        )
        for arg, items, _cap in checks:
            if items is None or (isinstance(items, (list, tuple)) and not items):
                continue
            if not (isinstance(items, (list, tuple)) and all(isinstance(s, str) for s in items)):
                return (f"{arg} must be a list of URL / path strings", "invalid_request")
        if image_url and (image_refs or video_refs or audio_refs):
            # Reviewed 09 combination law, widened to all three lists: the
            # first-frame slot and the reference lists are different doors
            # and a request may name only one of them (a keyframe condition
            # beside references ships only via end_image_url).
            return ("image_url and reference_*_urls cannot be combined: the first frame "
                    "and the reference lists are different doors. Send the first frame as "
                    "image_url alone, or the references alone.", "invalid_request")
        for arg, items, cap in checks:
            n = len(items or ())
            if not n:
                continue
            if n > cap:
                if cap:
                    return (f"{arg}: at most {cap} with this model, got {n}. Pass fewer.",
                            "invalid_request")
                return (f"{arg}: the model '{model_id}' takes none. Leave it out, or pick "
                        "a model that does in `hermes tools` → Video Generation "
                        "(operators: video_gen.openai_compat.models.<id>.capabilities."
                        "max_reference_*).", "invalid_request")
        return None

    def _build_reference_conditions(
        self,
        model_id: str,
        *,
        end_image_url: Optional[str],
        image_refs: Any,
        video_refs: Any,
        audio_refs: Any,
        caps: Dict[str, Any],
    ) -> "tuple[Optional[List[Dict[str, Any]]], Optional[tuple]]":
        """Build the ref2va ``conditions`` list for a multi-reference request
        (shape pinned at the module header; order = reference kinds
        image/video/audio, then the -1 keyframe — deterministic, and the
        docs' prompt tags key off the per-modality order, not the list
        position). Returns ``(conditions, None)`` or ``(None,
        (message, error_type))``.

        Doors that must be DECLARED before a payload may ship:
        ``conditions_task`` (the family wire route) and, when an end frame
        rides as a keyframe, ``supports_fl2va`` — an operator denial is
        effective at request time, same 09a law, re-checked here because
        config can move between the tool's gate and this call.
        """
        task = caps.get("conditions_task")
        if not (isinstance(task, str) and task.strip()):
            given = ", ".join(f"{arg} x{len(items or ())}"
                              for arg, items in (("reference_image_urls", image_refs),
                                                 ("reference_video_urls", video_refs),
                                                 ("reference_audio_urls", audio_refs))
                              if items)
            return None, (
                f"{given}: the model '{model_id}' declares no conditions_task — the "
                "multi-reference wire form (task + conditions, the MiniMax-H3 ref2va "
                "shape) is only defined for a family the server documents. Raise "
                "max_reference_* together with "
                "video_gen.openai_compat.models.<id>.capabilities.conditions_task, "
                "or pick a model that carries both.", "invalid_request")
        if end_image_url and not caps.get("supports_fl2va"):
            return None, (
                f"end_image_url as a ref2va keyframe needs a model whose capabilities "
                f"declare fl2va (served today by MiniMax-H3); '{model_id}' does not. "
                "Leave end_image_url out, or grant it per served id via "
                "video_gen.openai_compat.models.<id>.capabilities.supports_fl2va.",
                "invalid_request")
        conds: List[Dict[str, Any]] = []
        for arg, kind, items in (("reference_image_urls", "image", image_refs),
                                 ("reference_video_urls", "video", video_refs),
                                 ("reference_audio_urls", "audio", audio_refs)):
            for url in items or ():
                if not url.startswith(("http://", "https://")):
                    # A conditions entry rides as a `uri` the SERVER reads;
                    # a data:/local value has no conditions wire form on this
                    # client (the SDK's one file part is the first-frame
                    # slot, reserved by the legacy path) — refused, never
                    # inlined and never dropped.
                    return None, (
                        f"{arg}: {url[:40]!r}… is a data:/local value — a conditions "
                        "entry rides as a URI the server fetches, and this client has "
                        "no file-part transport for a named reference. Host it at an "
                        "http(s) URL, or send a single data:/local image as image_url "
                        "for a plain first-frame job.", "not_implemented")
                conds.append({"type": kind, "uri": url, "role": "reference"})
        if end_image_url:
            # Hybrid ref2va (docs §2): the ordered keyframes fl2va takes may
            # ride alongside >=1 reference; frame_index -1 = last frame. The
            # 09a http(s)-only rule carries over — the keyframe is a URI, so
            # a data:/local end frame has no wire form here either.
            if not end_image_url.startswith(("http://", "https://")):
                return None, (
                    "end_image_url: a ref2va keyframe rides as a URI — a data:/local end "
                    "frame has no conditions wire form (the 09a rule). Host the end frame "
                    "at an http(s) URL, or leave it out.", "not_implemented")
            unproven = _fl2va_unproven_refusal(model_id)
            if unproven is not None:
                return None, unproven
            conds.append({"type": "image", "uri": end_image_url,
                          "role": "keyframe", "frame_index": _KEYFRAME_INDEX})
        return conds, None

    def generate(
        self, prompt: str, *, model: Optional[str] = None, image_url: Optional[str] = None,
        end_image_url: Optional[str] = None,
        reference_image_urls: Optional[List[str]] = None, duration: Optional[int] = None,
        aspect_ratio: str = "16:9", resolution: str = "720p",
        negative_prompt: Optional[str] = None, audio: Optional[bool] = None,
        seed: Optional[int] = None, upscale: Optional[bool] = None,
        **kwargs: Any,  # unknown kwargs ignored per ABC contract
    ) -> Dict[str, Any]:
        prompt = (prompt or "").strip()
        if not prompt:
            return error_response(error="prompt is required", error_type="invalid_request", provider=self.name)
        api_key = self._api_key()
        if not api_key:
            return error_response(
                error=f"no bearer key: set {ENV_API_KEY} (or video_gen.openai_compat.api_key_env)",
                error_type="missing_credentials", provider=self.name)
        try:
            import openai
        except ImportError:
            return error_response(error="openai Python package not installed (pip install openai)",
                                  error_type="missing_dependency", provider=self.name)

        model_id = (model or "").strip() or self._resolved_model()
        base_url = self._base_url()

        def fail(error: str, error_type: str) -> Dict[str, Any]:
            return error_response(error=error, error_type=error_type, provider=self.name,
                                  model=model_id, prompt=prompt, aspect_ratio=aspect_ratio)

        # Inputs with nothing server-side to wire are refused FIRST
        # (t_69b3aa69), never dropped into **kwargs.
        dropped = _refuse_silent_drop(kwargs)
        if dropped is not None:
            return fail(dropped[0], dropped[1])

        caps = self.model_capabilities(model_id)
        video_refs = kwargs.get("reference_video_urls")
        audio_refs = kwargs.get("reference_audio_urls")

        # Reference gate NEXT — every input judged before any file is read.
        ref_error = self._check_references(
            model_id, image_url, reference_image_urls, video_refs, audio_refs, caps)
        if ref_error is not None:
            return fail(ref_error[0], ref_error[1])

        # ── clip edit (v2v) route — docs/design/video-input-capability-spec.md §3 ──
        # Core (check_media_request) has already judged video_url/
        # source_request_id against the declared video_input surface; the
        # provider re-validates none of those rules, it ROUTES. Read-shape
        # checks here only cover what routing itself needs: a usable string,
        # a declared spec to take task_type from, and bytes/URL that actually
        # resolve. `source_request_id` (provenance of a prior
        # video_generate result) is consumed at the tool/route boundary and
        # deliberately NEVER sent — the server surface has no such field and
        # an unknown JSON key risks a 400 for nothing (spec §3, superseding
        # the card's "pass through").
        video_clip = kwargs.get("video_url")
        has_clip = isinstance(video_clip, str) and bool(video_clip.strip())
        if video_clip is not None and not has_clip:
            return fail(
                "video_url must be a non-empty string: an http(s) URL, a data: URL, "
                "or a local file path", "invalid_request")
        has_end_frame = bool(end_image_url)

        # ── route decision (t_69b3aa69) ──
        # References beyond a single image own the request: the MiniMax
        # task/conditions pair rides instead of the 09a/09b task_type/
        # last_frame_url machinery, and the clip door is refused beside them
        # (H3 does not lower the generic video fields into reference
        # conditions — two video doors in one body is a guess).
        conds: Optional[List[Dict[str, Any]]] = None
        task_type = ""
        clip: Optional[Dict[str, Any]] = None
        if _needs_conditions_route(reference_image_urls, video_refs, audio_refs):
            if has_clip:
                return fail(
                    "video_url and the reference lists cannot be combined: a clip edit "
                    "rides the generic video_url field while references ride conditions, "
                    "and the H3 server does not lower the generic video fields into "
                    "reference conditions (MiniMax-H3 cookbook, V2V row). Send the clip "
                    "alone as video_url for a V2V edit, or the references alone.",
                    "invalid_request")
            conds, cond_error = self._build_reference_conditions(
                model_id, end_image_url=end_image_url,
                image_refs=reference_image_urls, video_refs=video_refs,
                audio_refs=audio_refs, caps=caps)
            if cond_error is not None:
                return fail(cond_error[0], cond_error[1])
        else:
            # End-frame SHAPE validation runs BEFORE routing (t_56a587d0): a
            # malformed keyframe pair is answered with its fix, not with the
            # proof gate — a caller who never passed a first frame must not be
            # told to run a GB10 smoke. ``_task_type_for`` stays the only
            # task_type emitter; these two refuse inputs, they emit nothing.
            if has_end_frame and not has_clip and not image_url:
                return fail(
                    "fl2va is a first+last keyframe task: pass the first frame as image_url "
                    "alongside end_image_url.", "invalid_request")
            if has_end_frame and not end_image_url.startswith(("http://", "https://")):
                # openai SDK videos.create carries exactly one file part
                # (input_reference, already taken by the first frame), so a
                # second keyframe only has the URL form on this client today.
                # Refused, never dropped — an inlined end frame would be lost.
                return fail(
                    "end_image_url must be an http(s) URL: this client ships the first frame as the only "
                    "file part, so a data:/local end frame has no wire form yet. Host the end frame at an "
                    "http(s) URL, or pass just image_url for a plain image-to-video job.",
                    "not_implemented")
            task_type = self._task_type_for(
                model_id, has_clip=has_clip, has_end_frame=has_end_frame)
            if isinstance(task_type, tuple):
                return fail(task_type[0], task_type[1])
            if has_clip:
                try:
                    clip = _clip_wire_fields(video_clip.strip())
                except (ValueError, OSError) as exc:
                    return fail(f"video input could not be routed: {exc}", "invalid_request")

        call_kwargs: Dict[str, Any] = {"model": model_id, "prompt": prompt}
        if duration:
            call_kwargs["seconds"] = str(duration)
        size = _size_for(resolution, aspect_ratio)
        if size:
            call_kwargs["size"] = size
        extra_body: Dict[str, Any] = {}
        if negative_prompt:
            extra_body["negative_prompt"] = negative_prompt
        if seed is not None:
            extra_body["seed"] = seed
        if conds is None and not image_url and reference_image_urls:
            # Legacy first-frame slot: the ONE image this gate let through
            # (more fires the conditions route) IS the first frame. The old
            # "keep only the first" truncation is gone — a list that still
            # had something to truncate can never reach this line.
            image_url = reference_image_urls[0]
        try:
            for field, value in self._reference_kwargs(image_url).items():
                if field == "reference_url":
                    # openai SDK videos.create() takes no reference_url parameter
                    # (TypeError on 2.54.0) — server-extension fields go through
                    # extra_body, which lands top-level in the request either way.
                    extra_body["reference_url"] = value
                else:
                    call_kwargs[field] = value
        except (ValueError, OSError) as exc:
            return fail(f"image reference could not be read: {exc}", "invalid_request")
        if conds is not None:
            # ref2va payload (t_69b3aa69): MiniMax request fields, NOT the
            # generic task_type enum — see the module header for the wire
            # proof. task and conditions always ride together.
            extra_body["task"] = caps["conditions_task"]
            extra_body["conditions"] = conds
        elif task_type:
            # Single emitter (media-combine): both the V2V clip route and the
            # fl2va keyframe route write it HERE, never at their own call
            # site. task_type is EXPLICIT with every clip on the wire:
            # "omitting lets the server pick when unambiguous", and clip +
            # prompt is exactly the ambiguous shape (spec §2). Extension
            # JSON fields ride extra_body (flattened top-level, the
            # seed/negative_prompt precedent); the clip-upload route has no
            # create() parameter for the clip and ships the whole create as
            # _upload_clip's multipart, where extra_body merges into body.
            extra_body["task_type"] = task_type
        clip_upload: Optional[bytes] = None
        if clip is not None:
            if "video_url" in clip:
                extra_body["video_url"] = clip["video_url"]
            else:
                # No videos.create parameter exists for a clip FILE on
                # 2.54.0 (measured signature — the old video_reference kwarg
                # was a TypeError); _upload_clip sends it the way the
                # server's create_video form declares it.
                clip_upload = clip["video_reference"]
        if has_end_frame and conds is None:
            # t_048064f7: the pinned v0.5.22 server has no last_frame_url
            # FIELD (protocol.py VideoGenerationsRequest) and no FL2VA enum
            # member — it answers "fl2va" with its own 400 at submit, never a
            # silent drop (ruling Q5: the server stays the authority). On the
            # conditions route the end frame rode as a keyframe condition
            # instead — this emitter never fires there.
            extra_body["last_frame_url"] = end_image_url
        # ── server tunables (t_5eac6299, MEDIA-09d) ──
        # Resolution + the supports_upscale gate in one place
        # (_wired_tunables); values cross VERBATIM — no range/clamp/coercion
        # client-side, ruling Q5 — and an absent field ships NO key, so the
        # server default stays authoritative. Judged against the RESOLVED
        # model's own capabilities, same re-check discipline as fl2va/references.
        tunables, tunables_refuse = _wired_tunables(
            kwargs.get("model_options"), upscale,
            bool(self.model_capabilities(model_id).get("supports_upscale")))
        if tunables_refuse is not None:
            return fail(tunables_refuse, "invalid_request")
        extra_body.update(tunables)
        if extra_body:
            call_kwargs["extra_body"] = extra_body

        client_kwargs: Dict[str, Any] = {"api_key": api_key, "base_url": base_url}
        try:  # env-only-proxy client so a macOS system proxy can't swallow the LAN endpoint (#64888)
            from agent.process_bootstrap import build_keepalive_http_client

            http_client = build_keepalive_http_client(base_url)
            if http_client is not None:
                client_kwargs["http_client"] = http_client
        except Exception:  # noqa: BLE001 — plain SDK client still works
            logger.debug("keepalive http client unavailable; using SDK default", exc_info=True)
        client = openai.OpenAI(**client_kwargs)

        try:
            try:
                if clip_upload is not None:
                    # Clip FILE route — the only shape videos.create cannot
                    # take on 2.54.0 (see _upload_clip).
                    job = _upload_clip(client, call_kwargs, clip_upload)
                elif conds is not None:
                    # ref2va route — the shape create() cannot ENCODE: it
                    # forces multipart and explodes the task/conditions
                    # pair into form names the pinned server has nowhere
                    # to read (t_66a388b7). Ship the docs §4 JSON request.
                    job = _create_json(client, call_kwargs)
                else:
                    job = client.videos.create(**call_kwargs)
                # Poll until terminal — ruling Q5: no client deadline. The ONLY
                # early exit is a lost job (404): process-local store, gone with
                # the unit (§2), so re-polling can never succeed.
                while getattr(job, "status", None) not in _TERMINAL:
                    time.sleep(self._poll_interval())
                    try:
                        job = client.videos.retrieve(job.id)
                    except Exception as exc:  # noqa: BLE001 — classify below
                        status_code = getattr(exc, "status_code", None)
                        if status_code == 404:
                            return fail(
                                f"video job {job.id} vanished (status poll 404) — the serving unit "
                                "restarts its job store; re-submit the request", "job_failed")
                        raise
            except Exception as exc:  # noqa: BLE001 — surface any SDK/API failure uniformly
                logger.debug("openai_compat video generation failed", exc_info=True)
                return fail(f"openai_compat video generation failed: {exc}", "api_error")

            status = getattr(job, "status", None)
            if status not in _OK:
                job_error = getattr(job, "error", None)
                return fail(str(job_error) if job_error else f"video job ended with status={status!r}",
                            "job_failed")

            # Output: delivery URL in data[] (relative URLs are resolved against
            # the proxy base, media-serving.md §2 b64_json/url exactness), else
            # the download endpoint GET /v1/videos/{id}/content.
            url = None
            for item in getattr(job, "data", None) or []:
                raw_url = (item.get("url") if isinstance(item, dict) else getattr(item, "url", None)) or None
                if raw_url:
                    # SGLang's url form is root-relative ("/v1/videos/<id>/content");
                    # urljoin against the base replaces the path from the origin, so
                    # this yields .../v1/videos/<id>/content — not a doubled /v1/v1.
                    url = urljoin(base_url, raw_url) if raw_url.startswith("/") else raw_url
                    break
            try:
                if url:
                    # URL built from the operator's own configured base_url =>
                    # trusted origin (LAN proxy is allowed without the SSRF gate).
                    video_ref = str(save_url_video(url, prefix=self.name,
                                                   headers={"Authorization": f"Bearer {api_key}"},
                                                   trusted_origin=True))
                else:
                    video_ref = str(save_bytes_video(client.videos.download_content(job.id).read(),
                                                     prefix=self.name))
            except Exception as exc:  # noqa: BLE001
                if not url:
                    return fail(f"video job succeeded but no output could be retrieved: {exc}", "empty_response")
                logger.debug("openai_compat: local save failed (%s); returning URL", exc)
                video_ref = url

            return success_response(
                video=video_ref, model=model_id, prompt=prompt,
                modality="video" if clip else ("image" if image_url else "text"),
                aspect_ratio=aspect_ratio,
                duration=duration or 0, provider=self.name,
                extra={"job_id": getattr(job, "id", "")})
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                close()


def register(ctx) -> None:
    """Plugin entry point — wire ``OpenAICompatVideoGenProvider`` into the registry."""
    ctx.register_video_gen_provider(OpenAICompatVideoGenProvider())
