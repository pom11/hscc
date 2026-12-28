"""Test harness for the openai_compat video plugin (card t_ec488ce3).

The suite runs against a real HTTP server on 127.0.0.1 built from the STANDARD
LIBRARY http.server — a fixture, never a live media unit (operator ruling:
fake server only). The job lifecycle (queued -> in_progress -> completed) and
the URL form of the finished job (root-relative ``/v1/videos/<id>/content``)
mirror docs/design/media-serving.md §2.
"""

import importlib.util
import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

# ── pinned-server surface (media-combine wire table, verbatim) ───────────────
# Fields of VideoGenerationsRequest at the image the media recipes pin
# (lmsysorg/sglang v0.5.22-cu130):
#   multimodal_gen/runtime/entrypoints/openai/protocol.py:120-170
#   multimodal_gen/runtime/entrypoints/openai/video_api.py:474-508 (Form sig)
#   multimodal_gen/configs/task_type.py:23-36 (ModelTaskType members)
# The fake server below REJECTS anything outside these — the real server is
# extra="allow" and swallows unknown JSON keys silently, so strictness lives
# here: a field the pinned server does not read may never be sent.
# ``last_frame_url`` is DELIBERATELY absent from the field set — it is not a
# request field at this build; ``_unknown_task`` allows it ONLY bundled with
# the fl2va task (the A-lane pair, which the pinned server 400s on task
# first). An orphan last_frame_url is a bug, here always.
_SERVER_JSON_FIELDS = frozenset({
    "prompt", "enhance_prompt", "input_reference", "reference_url",
    "video_path", "video_url", "task_type", "model", "n",
    "num_outputs_per_prompt", "seconds", "size", "fps", "num_frames",
    "seed", "generator_device", "width", "height", "num_inference_steps",
    "guidance_scale", "guidance_scale_2", "true_cfg_scale",
    "negative_prompt", "max_sequence_length", "flow_shift",
    "enable_teacache", "enable_frame_interpolation",
    "frame_interpolation_exp", "frame_interpolation_scale",
    "frame_interpolation_model_path", "enable_upscaling",
    "upscaling_model_path", "upscaling_scale", "output_quality",
    "output_compression", "x264_preset", "output_path",
    "diffusers_kwargs", "perf_dump_path", "profile",
    "num_profiled_timesteps", "profile_all_stages",
    "last_frame_url",  # gated: only legal beside task_type=fl2va (see above)
    # Gated as a PAIR, never as orphans: the MiniMax-H3 request fields the
    # conditions route ships (t_69b3aa69). _unknown_conditions() below is
    # their gate — same discipline as last_frame_url: a name the strict face
    # allows only in the exact shape the serving pipeline declares.
    "task", "conditions",
})
# create_video multipart signature, video_api.py:474-508:
_MULTIPART_FORM_FIELDS = frozenset({
    "prompt", "model", "input_reference", "reference_url", "video_reference",
    "video_url", "video_path", "task_type", "n", "seconds", "size", "fps",
    "num_frames", "seed", "generator_device", "width", "height",
    "num_inference_steps", "guidance_scale", "guidance_scale_2",
    "true_cfg_scale", "negative_prompt", "max_sequence_length", "flow_shift",
    "enhance_prompt", "enable_teacache", "enable_frame_interpolation",
    "frame_interpolation_exp", "frame_interpolation_scale",
    "frame_interpolation_model_path", "enable_upscaling",
    "upscaling_model_path", "upscaling_scale", "output_quality",
    "output_compression", "x264_preset", "output_path",
})
# ModelTaskType members at the pin, video-side (task_type.py:23-36);
# "fl2va" is the plugin's A-lane spelling — NOT a server member, legal here
# only as the sent-then-400'd pair pinned by the fl2va route tests.
_SERVER_TASKS = {"T2V", "I2V", "TI2V", "T2I", "I2I", "TI2I", "I2M",
                 "VLA_ACTION", "V2V", "F2V"}


def _unknown_task(text: str):
    """400 detail when a body names a task the pinned server cannot parse,
    or an orphan last_frame_url. Mirrors ModelTaskType.parse
    (``strip().upper()`` by ENUM NAME, task_type.py:40-48)."""
    m = re.search(r"(?:\"task_type\"\s*:\s*\"([^\"]*)\"|name=\"task_type\"\r\n"
                  r"(?:[^\r\n]*\r\n)*?\r\n([^\r\n]+))", text)
    task = None
    if m:
        task = (m.group(1) or m.group(2) or "").strip()
    if task is not None and task:
        if task.upper() not in _SERVER_TASKS and task != "fl2va":
            return (f"Unknown task_type {task!r}; choose from "
                    f"{sorted(_SERVER_TASKS)}")
    if "last_frame_url" in text and task != "fl2va":
        return "last_frame_url is not a request field of the pinned server"
    return None


# MiniMax-H3 request vocabulary (t_69b3aa69), docs.sglang.io
# cookbook/diffusion/MiniMax/MiniMax-H3.md §2 + §4: the strict face admits
# `task`/`conditions` ONLY as the pipeline-shaped pair — the generic
# v0.5.22 request has no such fields, so this gate is what keeps an orphan
# or a malformed condition from ever reading green.
_MINIMAX_TASKS = {"t2va", "fl2va", "ref2va"}
_CON_TYPES = {"image", "video", "audio", "video_audio"}
_CON_ROLES = {"reference", "keyframe"}


def _unknown_conditions(body):
    """400 detail when the JSON body's task/conditions pair is not the
    shape the H3 pipeline declares. Mirrors the docs' task table:
    task ∈ {t2va, fl2va, ref2va}; conditions is a list; ref2va needs >=1
    reference condition (a hybrid may add keyframes); a keyframe names
    frame_index from {0, -1}; a reference never does. task (MiniMax) and
    task_type (generic) never share a body — one request, one task plane."""
    if "task" not in body and "conditions" not in body:
        return None
    task = body.get("task")
    if task not in _MINIMAX_TASKS:
        return f"unknown task {task!r}; MiniMax-H3 reads {sorted(_MINIMAX_TASKS)}"
    if "conditions" not in body:
        return f"task={task!r} must ship conditions (the docs pair them)"
    if "task_type" in body:
        return "task (MiniMax) and task_type (generic) cannot share one request body"
    conds = body["conditions"]
    if not isinstance(conds, list):
        return "conditions must be a list of condition objects"
    refs = 0
    frames = set()
    for c in conds:
        if not isinstance(c, dict):
            return f"condition {c!r} is not an object"
        if c.get("type") not in _CON_TYPES:
            return f"condition type {c.get('type')!r} not in {sorted(_CON_TYPES)}"
        role = c.get("role")
        if role not in _CON_ROLES:
            return f"condition role {role!r} not in {sorted(_CON_ROLES)}"
        uri = c.get("uri")
        if not (isinstance(uri, str) and uri):
            return "condition uri must be a non-empty string"
        if role == "keyframe":
            if c.get("frame_index") not in (0, -1):
                return "keyframe condition needs frame_index 0 or -1"
            frames.add(c["frame_index"])
        else:
            refs += 1
            if "frame_index" in c:
                return "reference conditions carry no frame_index"
    if len(frames) == 2 and frames != {0, -1}:
        return "keyframe frame_index sets are [0], [-1], [0, -1]"
    if task == "ref2va" and refs < 1:
        return "ref2va needs at least one reference condition (keyframes alone are fl2va)"
    if task == "fl2va" and refs:
        return "fl2va takes keyframe conditions only"
    if task == "t2va" and conds:
        return "t2va ships conditions: []"
    return None

_PLUGIN_PATH = (Path(__file__).resolve().parents[2]
                / "install" / "hscc-plugins" / "video_gen" / "openai_compat" / "__init__.py")

FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42FAKE-VIDEO-BYTES-PADDING-PADDING0"

# ── fake hermes-core seams (offline suite: no operator env, no live secrets,
#    no real cache dir) ───────────────────────────────────────────────────────

_FAKE_SECRETS = {}   # env-var NAME -> value, populated per test
_CFG = {}            # stand-in for config.yaml (video_gen section)


class _SecretScope:
    """get_secret_str(name) — reads _FAKE_SECRETS, '' when unset (mirrors
    agent.secret_scope with nothing configured)."""

    @staticmethod
    def get_secret_str(name, default=""):
        return _FAKE_SECRETS.get(name, default)


class _ProviderMedia:
    """agent.provider_media save helpers — record calls, write into tmp_path."""

    calls = []
    tmp = None

    @staticmethod
    def save_bytes(kind, raw, *, prefix, extension):
        _ProviderMedia.calls.append(("bytes", kind, len(raw), prefix, extension))
        p = Path(_ProviderMedia.tmp) / f"saved.{extension}"
        p.write_bytes(raw)
        return p

    @staticmethod
    def save_url(kind, url, *, headers=None, trusted_origin=False, **kw):
        _ProviderMedia.calls.append(("url", kind, url, headers, trusted_origin))
        p = Path(_ProviderMedia.tmp) / "saved_from_url.mp4"
        p.write_bytes(FAKE_MP4)
        return p


class _VideoGenProvider:
    """ABC stand-in carrying the module-level helpers the plugin imports."""

    name = ""
    COMMON_ASPECT_RATIOS = ("16:9", "9:16", "1:1", "4:3", "3:4", "3:2", "2:3", "21:9")

    def capabilities(self):
        return {}

    def list_models(self):
        return []

    def default_model(self):
        models = self.list_models()
        return models[0].get("id") if models else None

    @staticmethod
    def error_response(**kw):
        return {**kw, "success": False, "video": None}

    @staticmethod
    def success_response(**kw):
        # Mirrors core: `extra` keys merge at top level without overriding.
        extra = kw.pop("extra", None) or {}
        payload = {**kw, "success": True}
        for k, v in extra.items():
            payload.setdefault(k, v)
        return payload

    @staticmethod
    def save_bytes_video(raw, prefix="video", extension="mp4"):
        return _ProviderMedia.save_bytes("videos", raw, prefix=prefix, extension=extension)

    @staticmethod
    def save_url_video(url, prefix="video", headers=None, trusted_origin=False, **kw):
        return _ProviderMedia.save_url("videos", url, headers=headers, trusted_origin=trusted_origin)


class _Obj(dict):
    """Dict with attribute access, like the openai SDK's pydantic models
    (the plugin reads job.status via getattr)."""

    def __getattr__(self, k):
        try:
            return self[k]
        except KeyError:
            raise AttributeError(k)


def _to_obj(d):
    if isinstance(d, dict):
        return _Obj({k: _to_obj(v) for k, v in d.items()})
    if isinstance(d, list):
        return [_to_obj(v) for v in d]
    return d


class _ForceMultipartDict(dict):
    """Mirror of openai._base_client.ForceMultipartDict (measured 2.54.0):
    an EMPTY dict that is truthy. httpx chooses multipart off the
    truthiness of ``files``, and the real ``_build_request`` swaps in this
    when a caller forced multipart/form-data with no file — which is why
    ``videos.create()`` is ALWAYS multipart, file or no file (t_11753ae4).
    Anything that wants the form transport without a file part passes this.
    """

    def __bool__(self):
        return True


# ── the fake server (SGLang-Diffusion-shaped /v1/videos) ────────────────────

class FakeSGLang:
    def __init__(self):
        self.mode = "happy"          # happy | url | fail | poll404 | create400
        self.create400_message = "Invalid size: 1024x1024 is not supported"
        self.base_url = ""
        self.create_calls = []       # parsed JSON bodies of POST /v1/videos
        self.create_multipart = []   # (content_type, raw_body) when multipart
        self.poll_count = 0
        self.content_headers = []    # Authorization headers on content GETs
        self.auth_seen = set()       # every Authorization header observed

    def status_for(self, n):
        if self.mode == "fail":
            return ("failed", {"code": "server_error", "message": "denoise OOM"}) if n >= 1 else ("queued", None)
        if self.mode == "poll404":
            return ("in_progress", None) if n == 1 else ("__gone__", None)
        return ("completed", None)


class _HttpError(Exception):
    def __init__(self, status_code, msg=""):
        super().__init__(msg)
        self.status_code = status_code


def make_handler(fake: FakeSGLang):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # silence per-request stderr spam
            pass

        def _read_body(self):
            # The real openai SDK POSTs this endpoint chunked (no content-length).
            if self.headers.get("transfer-encoding", "").lower() == "chunked":
                raw = b""
                while True:
                    size = int(self.rfile.readline().strip(), 16)
                    if size == 0:
                        break
                    raw += self.rfile.read(size)
                    self.rfile.readline()  # CRLF after chunk data
                self.rfile.readline()  # stream-terminating CRLF
                return raw
            return self.rfile.read(int(self.headers.get("content-length", 0)))

        def _record_auth(self):
            auth = self.headers.get("authorization", "")
            fake.auth_seen.add(auth)
            return auth

        def _json(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _create400(self, detail):
            return self._json(400, {"error": {
                "message": f"Invalid request body: {detail}",
                "type": "invalid_request_error"}})

        def do_POST(self):
            auth = self._record_auth()
            if self.path == "/v1/videos":
                ctype = self.headers.get("content-type", "")
                raw = self._read_body()
                if fake.mode == "create400":
                    return self._json(400, {"error": {
                        "message": fake.create400_message,
                        "type": "invalid_request_error"}})
                model = None
                if "multipart/form-data" in ctype:
                    # Part names and text fields the pinned create_video
                    # signature declares (video_api.py:474-508). A part
                    # name or form field the real server does not declare
                    # never reaches create_multipart (the JSON-extra fold,
                    # video_api.py:591-599, is the only way a text field
                    # beyond the signature is read — mirrored by allowing
                    # any _SERVER_JSON_FIELDS name).
                    names = {n.decode() for n in re.findall(rb'\bname="([^"]+)"', raw)}
                    bad_fields = sorted(n for n in names
                                        if n not in _MULTIPART_FORM_FIELDS
                                        and n not in _SERVER_JSON_FIELDS)
                    if bad_fields:
                        return self._create400(
                            f"unknown form field(s) {bad_fields} are not "
                            "fields of the pinned server")
                    bad = _unknown_task(raw.decode("utf-8", "replace"))
                    if bad:
                        return self._create400(bad)
                    fake.create_multipart.append((ctype, raw))
                else:
                    body = json.loads(raw or b"{}")
                    unknown = sorted(set(body) - _SERVER_JSON_FIELDS)
                    if unknown:
                        # The pinned server is extra="allow" (it swallows
                        # unknowns); THIS fake is the strict face — the card
                        # law is that we never SEND one, and a test that
                        # invents a field must die here, not on a real unit.
                        return self._create400(
                            f"unknown field(s) {unknown} are not request fields "
                            "of the pinned server")
                    bad = _unknown_task(json.dumps(body, sort_keys=True))
                    if bad:
                        return self._create400(bad)
                    bad = _unknown_conditions(body)
                    if bad:
                        return self._create400(bad)
                    fake.create_calls.append(body)
                    model = body.get("model")
                return self._json(200, {"id": "job1", "object": "video", "status": "queued",
                                        "progress": 0, "model": model, "created": 1730000000})
            return self._json(404, {"error": {"message": f"no route {self.path}"}})

        def do_GET(self):
            auth = self._record_auth()
            if self.path == "/v1/videos/job1":
                fake.poll_count += 1
                status, err = fake.status_for(fake.poll_count)
                if status == "__gone__":
                    return self._json(404, {"error": {"message": "job not found"}})
                job = {"id": "job1", "object": "video", "status": status,
                       "progress": 100 if status == "completed" else 40}
                if err:
                    job["error"] = err
                if status == "completed" and fake.mode == "url":
                    job["data"] = [{"url": "/v1/videos/job1/content"}]
                return self._json(200, job)
            if self.path == "/v1/videos/job1/content":
                fake.content_headers.append(auth)
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(FAKE_MP4)))
                self.end_headers()
                self.wfile.write(FAKE_MP4)
                return
            return self._json(404, {"error": {"message": f"no route {self.path}"}})

        def do_DELETE(self):
            self._record_auth()
            return self._json(200, {"id": "job1", "object": "video", "deleted": True})

    return Handler


@pytest.fixture()
def fake_server():
    fake = FakeSGLang()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(fake))
    srv.daemon_threads = True  # keep-alive handlers must not outlive the fixture
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    fake.base_url = f"http://127.0.0.1:{srv.server_address[1]}/v1"
    try:
        yield fake
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


# ── openai-SDK-shaped stub over httpx (same transport, no SDK import) ───────

def _make_openai_stub():
    import httpx

    mod = type(sys)("openai")

    class OpenAI:
        def __init__(self, api_key, base_url, http_client=None):
            self.api_key = api_key
            self.base_url = base_url.rstrip("/")
            self._client = http_client or httpx.Client(timeout=30.0)
            self.videos = _Videos(self)

        def close(self):
            self._client.close()

        def post(self, path, *, cast_to, body=None, content=None, options=None,
                 files=None, stream=False, stream_cls=None):
            # Signature PINNED to openai 2.54.0 OpenAI.post(path, *, cast_to,
            # body, content, options, files, stream, stream_cls) — no **kw.
            # Models the one combination the plugin uses (body+files =
            # multipart) the way _base_client does it: body fields become form
            # fields, files become file parts, Authorization rides the client.
            # A manually forced "Content-Type: multipart/form-data" header —
            # what videos.create sets, and what our clip route mirrors — is
            # DROPPED here because httpx regenerates it WITH the boundary,
            # exactly as the real client's request builder does.
            if content is not None or stream or stream_cls is not None:
                raise AssertionError("fake OpenAI.post models body+files only")
            if options not in (None, {}, {"headers": {"Content-Type": "multipart/form-data"}}):
                raise AssertionError(
                    f"fake OpenAI.post does not model options={options!r} "
                    "beyond the multipart Content-Type header")
            if not isinstance(cast_to, type):
                raise AssertionError("fake OpenAI.post expects a cast_to type")
            headers = {"Authorization": f"Bearer {self.api_key}"}
            # Transport mirrors the real _build_request's two branches
            # (measured 2.54.0, t_66a388b7): a forced multipart Content-Type
            # (or any file) turns body into form fields with httpx
            # regenerating the header WITH the boundary; with neither, body
            # goes out as application/json verbatim — the branch
            # _create_json rides. The real client also swaps a falsy files
            # for a truthy ForceMultipartDict under the forced header;
            # mirror that so a forced-header post with no file is still
            # multipart here, never the urlencoded shape the real client
            # can never send.
            forced = options == {"headers": {"Content-Type": "multipart/form-data"}}
            if forced or files:
                r = self._client.post(self.base_url + path, headers=headers,
                                      data=body or {},
                                      files=files or _ForceMultipartDict())
            else:
                r = self._client.post(self.base_url + path, headers=headers,
                                      json=body or {})
            if r.status_code >= 400:
                raise _HttpError(r.status_code, r.text[:200])
            r.raise_for_status()
            return _to_obj(r.json())

    class _Videos:
        def __init__(self, owner):
            self.owner = owner

        def _headers(self):
            return {"Authorization": f"Bearer {self.owner.api_key}"}

        def create(self, *, prompt, input_reference=None, model=None, seconds=None,
                   size=None, extra_headers=None, extra_query=None,
                   extra_body=None, timeout=None):
            # Signature PINNED to openai 2.54.0 Videos.create — exactly these
            # parameters, NO **kw (t_d1e65628). The old shape accepted
            # video_reference, reference_url and **kw, so the plugin's
            # `videos.create(video_reference=bytes)` — a TypeError on the real
            # library — was green here. test_fake_harness_matches_real_sdk_signatures
            # (the e2e file, gated on openai being importable) enforces parity.
            # extra_query/timeout carry no transport here; refusing them non-None
            # keeps the fake from swallowing a call whose effect it cannot model.
            if extra_headers is not None or extra_query is not None or timeout is not None:
                raise AssertionError(
                    "fake Videos.create does not model extra_headers/extra_query/timeout")
            data = {"prompt": prompt, "model": model}
            if seconds:
                data["seconds"] = seconds
            if size:
                data["size"] = size
            if extra_body:
                data.update(extra_body)
            # t_66a388b7: the REAL create() is ALWAYS multipart, file part or
            # not (openai/resources/videos.py forces the Content-Type header
            # and _build_request swaps falsy files for a truthy
            # ForceMultipartDict). The old `json=data` branch when
            # input_reference was None was a transport the real client can
            # never send — the exact gap that let the ref2va conditions
            # route ship green without ever touching a real wire. No
            # list-of-objects may ride form fields either: the real
            # encoder explodes them into `name[][key]` fields, and httpx
            # (faithfully enough for a gate) refuses non-primitive data
            # outright — a shape that fails HERE rather than on a real
            # server is the point of the stub.
            if input_reference is not None:
                files = {"input_reference": ("reference.png", bytes(input_reference))}
            else:
                files = _ForceMultipartDict()
            r = self.owner._client.post(self.owner.base_url + "/videos",
                                        headers=self._headers(), data=data, files=files)
            if r.status_code >= 400:
                raise _HttpError(r.status_code, r.text[:200])
            r.raise_for_status()
            return _to_obj(r.json())

        def retrieve(self, video_id, *, extra_headers=None, extra_query=None,
                     extra_body=None, timeout=None):
            # PINNED to openai 2.54.0 Videos.retrieve(video_id, *, extra_headers,
            # extra_query, extra_body, timeout) — no **kw.
            if extra_headers is not None or extra_query is not None or timeout is not None:
                raise AssertionError(
                    "fake Videos.retrieve does not model extra_headers/extra_query/timeout")
            r = self.owner._client.get(f"{self.owner.base_url}/videos/{video_id}",
                                       headers=self._headers())
            if r.status_code == 404:
                raise _HttpError(404, "job not found")
            r.raise_for_status()
            return _to_obj(r.json())

        def download_content(self, video_id, *, variant=None, extra_headers=None,
                             extra_query=None, extra_body=None, timeout=None):
            # PINNED to openai 2.54.0 Videos.download_content(video_id, *,
            # variant, extra_headers, extra_query, extra_body, timeout) — no **kw.
            # The real return (HttpxBinaryResponseContent) is read via .read()
            # exactly as the _R below.
            if variant is not None:
                raise AssertionError("fake Videos.download_content does not model variant")
            if extra_headers is not None or extra_query is not None or timeout is not None:
                raise AssertionError(
                    "fake Videos.download_content does not model "
                    "extra_headers/extra_query/timeout")
            r = self.owner._client.get(f"{self.owner.base_url}/videos/{video_id}/content",
                                       headers=self._headers())
            if r.status_code >= 400:
                raise _HttpError(r.status_code, r.text[:200])
            r.raise_for_status()

            class _R:
                def read(self_inner):
                    return r.content

            return _R()

    mod.OpenAI = OpenAI
    # `openai.types.video` import surface: the plugin's _upload_clip does
    # `from openai.types.video import Video` (the real client's cast_to).
    # Register the package chain so the import resolves without the real
    # package; the fake post() below never instantiates Video.
    types_mod = type(sys)("openai.types")
    types_mod.__path__ = []  # package, so openai.types.video resolves
    video_mod = type(sys)("openai.types.video")

    class Video:  # shape-only cast_to; fake post() returns _Obj dicts
        pass

    video_mod.Video = Video
    types_mod.video = video_mod
    mod.types = types_mod
    # Extra sys.modules entries the plugin fixture must install/restore
    # alongside "openai" itself.
    mod._stub_submodules = {"openai.types": types_mod,
                            "openai.types.video": video_mod}
    return mod


# ── plugin import fixture (stubbed seams, restored after) ───────────────────

@pytest.fixture()
def plugin(tmp_path, monkeypatch):
    """Import the plugin file with hermes-core seams stubbed. Yields the module.

    HOME points at a tmp fake home for every plugin test (t_56a587d0): the
    fl2va proof gate reads ``~/.hscc/video_gen_fl2va_smoke.json`` at request
    time, and a suite that forgot the seam would read — and grade itself
    against — the OPERATOR's real smoke records. Tests that want a record
    plant one via :func:`fl2va_smoke_record` into the same tmp home.
    """
    _ProviderMedia.calls = []
    _ProviderMedia.tmp = str(tmp_path)
    _FAKE_SECRETS.clear()
    _CFG.clear()
    fake_home = tmp_path / "fake-home"
    (fake_home / ".hscc").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("USERPROFILE", raising=False)  # expanduser on Windows

    spec = importlib.util.spec_from_file_location("hscc_openai_compat_video_plugin", _PLUGIN_PATH)
    assert spec is not None and spec.loader is not None, f"plugin file missing: {_PLUGIN_PATH}"
    module = importlib.util.module_from_spec(spec)

    # Each seam must be a real module object: `from X import Y` resolves Y as an
    # attribute of sys.modules["X"], and a parent needs __path__ to be a package.
    def _mod(name, **attrs):
        m = type(sys)(name)
        for k, v in attrs.items():
            setattr(m, k, v)
        return m

    agent_mod = _mod("agent")
    agent_mod.__path__ = []  # package, so submodule attribute imports resolve

    hermes_cli_config = _mod("hermes_cli.config", load_config_readonly=lambda: {"video_gen": _CFG})

    openai_stub = _make_openai_stub()
    stubs = {
        "agent": agent_mod,
        "agent.secret_scope": _mod("agent.secret_scope", get_secret_str=_SecretScope.get_secret_str),
        "agent.video_gen_provider": _mod(
            "agent.video_gen_provider",
            VideoGenProvider=_VideoGenProvider,
            COMMON_ASPECT_RATIOS=_VideoGenProvider.COMMON_ASPECT_RATIOS,
            error_response=_VideoGenProvider.error_response,
            success_response=_VideoGenProvider.success_response,
            save_bytes_video=_VideoGenProvider.save_bytes_video,
            save_url_video=_VideoGenProvider.save_url_video,
        ),
        "hermes_cli": _mod("hermes_cli"),
        "hermes_cli.config": hermes_cli_config,
        "openai": openai_stub,
        # fake openai.types(.video) package chain — see _make_openai_stub.
        **openai_stub._stub_submodules,
    }
    saved = {name: sys.modules.get(name) for name in stubs}
    sys.modules.update(stubs)
    # 3.14 @dataclass resolves the class's string annotations through
    # sys.modules[cls.__module__] — an importlib-loaded module that was never
    # registered there reads as None and the decorator dies. Register it (and
    # the stubs stay restorable because the plugin name was never in
    # sys.modules before).
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(spec.name, None)
        for name, obj in saved.items():
            if obj is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = obj
        _CFG.clear()
        _FAKE_SECRETS.clear()


def set_key(**names):
    """Declare which fake env vars hold the bearer key (name -> value)."""
    _FAKE_SECRETS.update(names)


def set_cfg(**video_gen):
    """Populate the video_gen config stand-in for one test."""
    _CFG.clear()
    _CFG.update(video_gen)


def fl2va_smoke_record(tmp_path, model, status="pass"):
    """Append a smoke record to the plugin fixture's fake-home
    ``~/.hscc/video_gen_fl2va_smoke.json``; returns its path. The shape is
    pinned byte-for-pose against ``hscc-bootstrap/fl2va_smoke.py``'s writer
    by test_fl2va_smoke.py — this helper only plants, never vouches."""
    import json as _json
    root = tmp_path / "fake-home" / ".hscc"
    root.mkdir(parents=True, exist_ok=True)
    path = root / "video_gen_fl2va_smoke.json"
    doc = {"version": 1, "smokes": []}
    if path.exists():
        doc = _json.loads(path.read_text(encoding="utf-8"))
    doc.setdefault("smokes", []).append(
        {"model": model, "status": status, "task_type": "fl2va",
         "gb10_node": "fixture-node", "recorded_at": "2026-12-28T00:00:00Z"})
    path.write_text(_json.dumps(doc), encoding="utf-8")
    return path

def form_body(raw: bytes):
    """The plain-text form fields of a multipart create, as the
    create_video endpoint holds them: every value a STRING (declared
    Form types coerce server-side; seed arrives as "42", not 42 —
    read assertions that way). A STRICT view: raises on a file part or
    an exploded ``name[key]`` part — both are bugs on a form transport
    (file parts belong to the upload checks, an exploded list is the
    t_11753ae4 artifact and must never read as a shape to assert on).
    """
    parts = re.findall(
        rb'name="([^"]+)"(; filename="[^"]*")?\r\n\r\n(.*?)\r\n?--', raw, re.S)
    body = {}
    for name, filename, value in parts:
        n = name.decode()
        if filename:
            raise AssertionError(f"file part {n!r} is not a text form field")
        if "[" in n:
            raise AssertionError(
                f"exploded form field {n!r}: a list never ships whole over "
                "multipart — that is the t_11753ae4 defect shape")
        body[n] = value.decode("utf-8", "strict")
    return body


def last_form_body(fake):
    """Parsed text fields of the LAST multipart create seen by the fake
    server. Any submitted create lands here — a faithful stub's
    ``videos.create`` is always multipart, exactly like the real 2.54.0
    client (t_66a388b7)."""
    if not fake.create_multipart:
        raise AssertionError("no multipart create reached the server")
    return form_body(fake.create_multipart[-1][1])
