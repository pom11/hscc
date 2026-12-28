"""A recorded node pause reads as a SKIP with its reason (t_075ed406, d4).

``hscc verify`` ended ``Some checks failed`` while a node was paused on
purpose: the ``workers.json`` stream truthfully reports the parked node's
units as down, and ``chat_roundtrip`` cannot reach a model on a parked
node. A pause the overlay still records must read as skipped with its
reason; a node that is down WITHOUT a pause stays a failure.
"""

import json
from datetime import datetime, timezone

from hscc_daemon import verify


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _state(tmp_path, name, data):
    (tmp_path / name).write_text(json.dumps(data))


# ── daemon_streams row ───────────────────────────────────────────────────────

def _workers_stream(tmp_path, down, paused):
    _state(tmp_path, "workers.json", {
        "ok": not down, "total": 2, "online": 2 - len(down),
        "relaunched": [], "down": down, "paused": paused,
        "last_check": _now_iso(), "message": "x"})


def test_stream_fully_explained_by_recorded_pause_is_skipped(tmp_path):
    _workers_stream(tmp_path, ["dgx2:8001"], ["dgx2:8001"])
    res = verify.check_daemon_streams(
        state_dir=str(tmp_path),
        covering_fn=lambda h: {"reason": "maintenance window"}
        if h == "dgx2:8001" else None)
    assert res["ok"] is True, res
    assert "skipped" in res["detail"] and "maintenance window" in res["detail"]


def test_down_unit_without_a_pause_stays_a_failure(tmp_path):
    _workers_stream(tmp_path, ["dgx2:8001"], [])
    res = verify.check_daemon_streams(
        state_dir=str(tmp_path),
        covering_fn=lambda h: {"reason": "whatever"})
    assert res["ok"] is False and "workers.json: ok=False" in res["detail"]


def test_down_unit_beyond_the_pauseed_ones_stays_a_failure(tmp_path):
    _workers_stream(tmp_path, ["dgx2:8001", "dgx3:8002"], ["dgx2:8001"])
    res = verify.check_daemon_streams(
        state_dir=str(tmp_path),
        covering_fn=lambda h: {"reason": "maintenance window"})
    assert res["ok"] is False and "workers.json: ok=False" in res["detail"]


def test_pause_removed_after_the_stream_stays_a_failure(tmp_path):
    # Stream says paused; the overlay no longer records it — the two keys
    # must AGREE, or the fault reports (stale-excuse protection).
    _workers_stream(tmp_path, ["dgx2:8001"], ["dgx2:8001"])
    res = verify.check_daemon_streams(
        state_dir=str(tmp_path), covering_fn=lambda h: None)
    assert res["ok"] is False


def test_a_pause_covering_a_span_node_excuses_too(tmp_path):
    # host keyed on the span leader: covering() is the skip-seam question.
    _state(tmp_path, "proxy.json", {
        "ok": False, "last_check": _now_iso(),
        "down": ["dgx-span:8000"], "paused": ["dgx-span:8000"]})

    def cov(h):
        return {"reason": "tp span parked"} if h == "dgx-span:8000" else None

    res = verify.check_daemon_streams(state_dir=str(tmp_path),
                                      covering_fn=cov)
    assert res["ok"] is True, res


def test_real_shapes_unit_name_and_overlay_file(tmp_path, monkeypatch):
    # The shapes as the daemon writes them: the stream names the UNIT, the
    # overlay is keyed by host and lists that unit. No injected lookup.
    from hscc_daemon import node_pauses
    unit = "family-coding-model-x-248-8002"
    monkeypatch.setattr(node_pauses, "load", lambda directory=None: {"pauses": {
        "dgx2": {"reason": "cable swap", "units": [unit],
                 "span_nodes": ["dgx2"], "stopped": True}}})
    _workers_stream(tmp_path, [unit], [unit])
    res = verify.check_daemon_streams(state_dir=str(tmp_path))
    assert res["ok"] is True, res
    assert "dgx2: cable swap" in res["detail"]
    _workers_stream(tmp_path, ["other-unit"], ["other-unit"])
    assert verify.check_daemon_streams(state_dir=str(tmp_path))["ok"] is False


# ── chat_roundtrip row ───────────────────────────────────────────────────────

class _Proc:
    returncode = 1
    stdout = json.dumps({"error": "orchestrator /metrics unreachable"})
    stderr = ""


def test_chat_roundtrip_on_paused_orch_node_is_skipped(monkeypatch):
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _Proc())
    res = verify.run_chat_roundtrip(
        pause_covering=lambda h: {"reason": "GPU service window"},
        serving_loader=lambda: {"units": [
            {"role": "orchestrator", "nodes": ["dgx1"], "port": 8000}]})
    assert res["ok"] is None
    assert "skipped" in res["detail"] and "GPU service window" in res["detail"]


def test_chat_roundtrip_down_without_pause_stays_a_failure(monkeypatch):
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _Proc())
    res = verify.run_chat_roundtrip(
        pause_covering=lambda h: None,
        serving_loader=lambda: {"units": [
            {"role": "orchestrator", "nodes": ["dgx1"], "port": 8000}]})
    assert res["ok"] is False
