"""Record-keeping tests for the GB10 fl2va smoke runner (t_b7e5630b,
re-pointed at the LOCAL store by t_56a587d0).

No network: the SDK half is exercised through the create/retrieve seams, and
the record half is checked against the reader the plugin gate uses — the
fl2va_smoke store — not against the retired install-time gate.
"""

import json
from types import SimpleNamespace

import pytest

# Import order is load-bearing: the smoke module's own import registers the
# hscc-bootstrap sibling dir on sys.path, which is where its store lives.
import gb10_fl2va_smoke as smoke
import fl2va_smoke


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


# ── main(): the ONLY thing that records is a real pass ───────────────────────

def _args(tmp_path):
    return ["--base-url", "https://100.64.0.99:8000/v1",
            "--model", "MiniMax-H3",
            "--end-image-url", "https://example.invalid/end.png",
            "--gb10-node-label", "dgx-spark-2",
            "--records", str(tmp_path / "smokes.json")]


def test_main_records_on_pass_and_unlocks_the_reader(tmp_path, monkeypatch):
    monkeypatch.setenv("HSCC_PROXY_API_KEY", "sk-fake")
    monkeypatch.setattr(smoke, "run_fl2va",
                        lambda *a, **k: (True, "job x status=completed"))
    rc = smoke.main(_args(tmp_path))
    assert rc == 0
    doc = json.loads((tmp_path / "smokes.json").read_text(encoding="utf-8"))
    assert doc["smokes"][-1]["status"] == "pass"
    assert doc["smokes"][-1]["gb10_node"] == "dgx-spark-2"
    # The plugin gate's own reader sees it — writer and reader are one law.
    assert fl2va_smoke.has_passing_smoke(
        "MiniMax-H3", path=str(tmp_path / "smokes.json")) is True


def test_main_failure_writes_no_record(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HSCC_PROXY_API_KEY", "sk-fake")
    monkeypatch.setattr(smoke, "run_fl2va",
                        lambda *a, **k: (False, "job ended status=failed"))
    rc = smoke.main(_args(tmp_path))
    assert rc == 1
    assert not (tmp_path / "smokes.json").exists()
    assert "GB10-SMOKE: FAIL" in capsys.readouterr().err


def test_main_usage_errors(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HSCC_PROXY_API_KEY", "sk-fake")
    # Empty base-url.
    assert smoke.main(_args(tmp_path)[:1] + [""] + _args(tmp_path)[2:]) == 2
    # Non-http end-image-url.
    bad = _args(tmp_path)
    bad[5] = "ftp://nope/end.png"
    assert smoke.main(bad) == 2
    # No bearer key anywhere.
    monkeypatch.delenv("HSCC_PROXY_API_KEY")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert smoke.main(_args(tmp_path)) == 2


def test_main_needs_the_key_before_anything(tmp_path, monkeypatch):
    monkeypatch.delenv("HSCC_PROXY_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert smoke.main(_args(tmp_path)) == 2


def test_record_never_carries_the_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("HSCC_PROXY_API_KEY", "sk-fake")
    monkeypatch.setattr(smoke, "run_fl2va",
                        lambda *a, **k: (True, "job x status=completed"))
    args = _args(tmp_path) + [
        "--notes", "ran fine at 100.64.0.99:8000, host 100.64.0.7 too"]
    assert smoke.main(args) == 0
    blob = (tmp_path / "smokes.json").read_text(encoding="utf-8")
    assert "100.64.0.99" not in blob and "100.64.0.7" not in blob
    assert "<redacted-host>" in blob


def test_sanitize_scrubs_host_only():
    assert "100.64.0.99" not in smoke.sanitize(
        "boom at 100.64.0.99:8000/v1", "https://100.64.0.99:8000/v1")
    # A URL never seen stays verbatim (nothing to guess at).
    assert smoke.sanitize("plain text", "https://100.64.0.99:8000/v1") == \
        "plain text"


def test_tiny_start_frame_is_a_png():
    assert smoke.TINY_START_FRAME[:8] == b"\x89PNG\r\n\x1a\n"
