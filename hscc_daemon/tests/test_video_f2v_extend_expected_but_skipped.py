"""The EXTEND (`task_type=f2v`) path is tracked-but-unimplemented — pinned.

Card t_008d5848. SGLang Diffusion's `/v1/videos` task enum has a first-class
*extend* task: `F2V` ("video-prefix conditioning"), the same wire family as
`V2V` (docs/design/media-serving-support-matrix.md, addendum §1). No pipeline
in `sglang.multimodal_gen` implements it, and the closest model-native
candidate (LongCat-Video, MIT) has no server integration — so per that
matrix's recommendation we do NOT stub an implementation. This file is the
machine-visible half of that decision: CI keeps asserting the openai_compat
provider stays T2V/I2V-only, so the day someone adds a media unit that
advertises `F2V` in `supported_task_types`, this pin is the pointer to what
must be done first (per-model capabilities + a real pipeline), not a mystery
regression. Semantics: expected-but-skipped — the extend task is a pass that
asserts the gap still holds, never a skipped() placeholder that hides drift.

When this test reddens, delete it and implement for real: map the source clip
to `video_reference`/`video_url` + `task_type=F2V` behind a per-model
capability, per matrix §4 MEDIA-09b.

Lives in the `hscc_daemon` leg (and is listed in .github/scripts/leg_split.py)
precisely because it is the fleet's expected-but-skipped marker; it reuses the
plugin's own fake-server harness from hscc-bootstrap/tests via an explicit
path shim — the harness stubs every hermes-core seam, so nothing here touches
the operator env or a live unit.
"""

import sys
from pathlib import Path

_HARNESS_DIR = Path(__file__).resolve().parents[2] / "hscc-bootstrap" / "tests"
if str(_HARNESS_DIR) not in sys.path:
    sys.path.insert(0, str(_HARNESS_DIR))

from _video_plugin_harness import (  # noqa: E402,F401  — fixtures + helpers
    fake_server, last_form_body, plugin, set_key)

KEY = "sk-fak...-key"

# What a caller would naturally try for an extend/continue-clip ask. The
# Hermes `video_generate` surface has no first-class extend input yet
# (matrix §3); these are the shapes a client or a future tool arg would use.
_EXTENDISH_KWARGS = {
    "video_url": "https://example.invalid/clip.mp4",
    "video_reference": "/tmp/clip.mp4",
    "video_path": "/tmp/clip.mp4",
    "task_type": "f2v",
    "start_frame_url": "https://example.invalid/frame.png",
}


def test_f2v_task_type_never_reaches_the_wire(plugin, fake_server):
    """The provider's create payload carries NO `task_type` at all — not
    t2v, not v2v, and pinned: never f2v. Omitting `task_type` lets the
    server pick when unambiguous (matrix §1); declaring a task the serving
    model has no pipeline for would surface as the server's 400, and
    silently declaring it for every request would break today's T2V/I2V."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("continue this clip", model="Wan2.2-T2V-A14B")
    assert res["success"] is True, res
    # t_66a388b7 (this PR): a faithful stub's videos.create is ALWAYS
    # multipart, exactly like the real 2.54.0 client — a plain create lands
    # in create_multipart, never in the JSON create_calls. Migrated with the
    # rest of the harness consumers.
    assert not fake_server.create_calls  # a faithful create() never posts JSON
    body = last_form_body(fake_server)
    assert "task_type" not in body


def test_f2v_extend_inputs_are_dropped_not_forwarded(plugin, fake_server):
    """Extend-shaped inputs on a model with NO declared video_input (the
    configured Wan2.2 default): REFUSED, never silently dropped. media-combine
    supersedes this pin's original 'plain T2V render' expectation — a
    video_url on the call is now a first-class input the v2v route judges
    against the model's declared door, and a clip that cannot be honoured
    must never degrade into a silent T2V job (that silent job WAS the defect
    this pin was documenting). The remaining extend-ish kwargs
    (video_reference/video_path/task_type/start_frame_url) are unknown to
    the tool surface and stay off the wire; here the refusal happens before
    any of them could ride."""
    set_key(HSCC_PROXY_API_KEY=KEY)
    p = plugin.OpenAICompatVideoGenProvider()
    p._base_url = lambda: fake_server.base_url
    p._poll_interval = lambda: 0.05
    res = p.generate("continue this clip", model="Wan2.2-T2V-A14B",
                     **_EXTENDISH_KWARGS)
    assert res["success"] is False, res
    assert res["error_type"] == "invalid_request"
    assert "declares no video_input" in res["error"]
    # nothing was submitted at all — no task_type-less fallback job either
    assert not fake_server.create_calls


def test_f2v_capability_flags_stay_closed(plugin):
    """Capability surface stays honest about the gap: no video-input, no
    reference slots. Flipping any of these is the same event as
    implementing F2V/V2V for real — a declaration the serving model cannot
    honour is the defect this pin guards."""
    caps = plugin.OpenAICompatVideoGenProvider().capabilities()
    assert "video" not in caps["modalities"]
    assert caps["max_reference_images"] == 0
    assert set(_EXTENDISH_KWARGS) & set(caps) == set()
