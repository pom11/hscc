"""Record-keeping tests for the GB10 fl2va smoke runner (t_b7e5630b).

No network: the SDK half is exercised through the create/retrieve seams, and
the record half is checked against the gate it exists to satisfy.
"""

import json
from types import SimpleNamespace

import pytest

# Import order is load-bearing: the smoke module's own import registers the
# hscc-bootstrap sibling dir on sys.path, which is where its gate lives.
import gb10_fl2va_smoke as smoke
import gb10_smoke_gate

FL2VA_SOURCE = '''\
_MODEL_CAPS = {
    "minimaxh3": {"supports_audio": True, "supports_fl2va": True},
}
'''


def _repo(tmp_path):
    entry = tmp_path / gb10_smoke_gate.FL2VA_PAYLOAD_ENTRY
    entry.mkdir(parents=True)
    (entry / "__init__.py").write_text(FL2VA_SOURCE)
    return tmp_path


# ── run_fl2va: the request shape + polling, via seams ────────────────────────

def test_run_fl2va_mirrors_the_shipped_wire_shape():
    seen = {}

    def create_fn(**kw):
        seen.update(kw)
        return SimpleNamespace(id="job-1", status="completed", error=None)

    def retrieve_fn(job_id):  # never reached — create lands terminal
        raise AssertionError("no poll needed")

    ok, detail = smoke.run_fl2va(
        "https://100.64.0.99:8000/v1", "key", "MiniMax-H3",
        smoke.TINY_START_FRAME, "https://example.invalid/end.png",
        timeout_s=5, poll_s=0, create_fn=create_fn, retrieve_fn=retrieve_fn)
    assert ok, detail
    assert seen["model"] == "MiniMax-H3"
    assert seen["input_reference"] == smoke.TINY_START_FRAME
    # The fl2va pair the payload introduced: task_type + last_frame_url in
    # extra_body (never top-level kwargs — openai SDK rejects those).
    assert seen["extra_body"] == {
        "task_type": "fl2va",
        "last_frame_url": "https://example.invalid/end.png"}
    assert "top_level" not in seen


def test_run_fl2va_polls_until_completed():
    calls = {"n": 0}

    def create_fn(**kw):
        return SimpleNamespace(id="job-2", status="queued", error=None)

    def retrieve_fn(job_id):
        calls["n"] += 1
        return SimpleNamespace(id=job_id,
                               status="completed" if calls["n"] >= 2 else "in_progress",
                               error=None)

    ok, detail = smoke.run_fl2va(
        "https://x.invalid/v1", "key", "MiniMax-H3", b"png",
        "https://example.invalid/end.png", timeout_s=5, poll_s=0,
        create_fn=create_fn, retrieve_fn=retrieve_fn)
    assert ok and calls["n"] == 2


def test_run_fl2va_failed_job_is_a_fail():
    def create_fn(**kw):
        return SimpleNamespace(id="job-3", status="failed",
                               error="bad task_type")

    ok, detail = smoke.run_fl2va(
        "https://x.invalid/v1", "key", "MiniMax-H3", b"png",
        "https://example.invalid/end.png", timeout_s=5, poll_s=0,
        create_fn=create_fn,
        retrieve_fn=lambda j: pytest.fail("already terminal"))
    assert not ok and "bad task_type" in detail


def test_run_fl2va_api_error_is_a_fail():
    def create_fn(**kw):
        raise RuntimeError("404 connection error at 100.64.0.99:8000")

    ok, detail = smoke.run_fl2va(
        "https://100.64.0.99:8000/v1", "key", "MiniMax-H3", b"png",
        "https://example.invalid/end.png", timeout_s=5, poll_s=0,
        create_fn=create_fn,
        retrieve_fn=lambda j: None)
    assert not ok and "RuntimeError" in detail


# ── records: what the gate reads back ────────────────────────────────────────

def test_write_pass_record_satisfies_the_gate(tmp_path):
    repo = _repo(tmp_path)
    rec = smoke.write_pass_record(repo, "MiniMax-H3", "dgx-spark-2")
    assert rec["payload_sha256"] == \
        gb10_smoke_gate.payload_sha256(repo)
    d = gb10_smoke_gate.gate_decision(repo)
    assert d["ok"] is True, d["reasons"]


def test_write_pass_record_replaces_same_model_keeps_others(tmp_path):
    repo = _repo(tmp_path)
    reg = tmp_path / gb10_smoke_gate.SMOKE_RECORDS_REL
    reg.parent.mkdir(parents=True, exist_ok=True)
    reg.write_text(json.dumps(
        {"version": 1, "smokes": [
            {"model": "other", "status": "pass"},
            {"model": "MiniMax-H3", "status": "fail"}]}))
    smoke.write_pass_record(repo, "MiniMax-H3", "dgx-spark-2")
    doc = json.loads(reg.read_text())
    models = [r["model"] for r in doc["smokes"]]
    assert models == ["other", "MiniMax-H3"]  # replaced, not appended to a dup
    assert doc["smokes"][-1]["status"] == "pass"


def test_record_never_carries_the_endpoint(tmp_path):
    # A real base_url host AND a bare IPv4 pasted into notes both scrubbed.
    rec = smoke.write_pass_record(
        _repo(tmp_path), "MiniMax-H3", "dgx-spark-2",
        notes="ran fine at 100.64.0.99:8000, host 100.64.0.7 too",
        base_url="https://100.64.0.7:8000/v1")
    blob = json.dumps(rec)
    assert "100.64.0.99" not in blob and "100.64.0.7" not in blob
    assert "<redacted-host>" in rec["notes"]


def test_sanitize_scrubs_host_only():
    assert "100.64.0.99" not in smoke.sanitize(
        "boom at 100.64.0.99:8000/v1", "https://100.64.0.99:8000/v1")
    # A URL never seen stays verbatim (nothing to guess at).
    assert smoke.sanitize("plain text", "https://100.64.0.99:8000/v1") == \
        "plain text"


def test_tiny_start_frame_is_a_png():
    assert smoke.TINY_START_FRAME[:8] == b"\x89PNG\r\n\x1a\n"
