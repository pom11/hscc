"""PR 1194 review fixes on the --take-node reclaim — one test per review
point, each RED on the reviewed head 5178895e73.

Fakes only: no stop on a cluster, no apply on the cluster, no ssh, no real
sockets (every network reader is monkeypatched). What each test pins:

1  apply_template's FIRST check_take_node passes the real readers, so a
   MEDIA unit previews truthfully (it used to answer media_jobs_unreadable
   for every media node — the way BACK was refused every time) — and a
   media unit now goes there AND back through apply_template.
2a before a confirmed stop, the preview's own post-reclaim
   resolve + validate_resolved_plan gate runs; when it fails, NOTHING
   stops and serving.json never loses the record.
2b every exit AFTER a reclaim returns/raises puts the unit AND its
   serving.json record back.
3  a stop that raises or reports not-ok re-runs the unit's own launch
   command and NAMES the node's unconfirmed state.
4  the rollback runs through reclaim(resume=...) — the seam, not a
   re-derived default — and receives the plan's OWN unit record.
5  a media job is idle ONLY on a TERMINAL status (the
   install/hscc-plugins/video_gen/openai_compat _TERMINAL set, pinned
   equal); an unknown word or a missing status is still-working.
6  guard 6 asks each family SURVIVOR's server (/metrics or /v1/models)
   and requires at least one to answer — records are not servers.
7  the image-unit way back: GET /v1/videos IS served by an image unit
   (verified in the recipe's pinned v0.5.22 source — see the guard-8
   comment in take_node.py), so an empty page parses idle and the way
   back is open (no behaviour change was owed: the premise failed; the
   source lines are cited in the PR).
"""

import ast
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))          # repo root
PLUGIN_DIR = os.path.join(ROOT, "hscc-cluster")
sys.path.insert(0, PLUGIN_DIR)

import cluster_template as ct                     # noqa: E402
import take_node as tn                            # noqa: E402
import template_intent as ti                      # noqa: E402

sys.path.insert(0, os.path.join(PLUGIN_DIR, "tests"))
import test_take_node_reclaim as base             # noqa: E402

# pytest fixture re-export: the apply-surface fixture lives in the sibling
# file — alias it so it registers HERE too.
live_flash_next = base.live_flash_next

ORCH, N2, N3, N4 = base.ORCH, base.N2, base.N3, base.N4

# The autouse fixture below replaces the default readers for the apply/guard
# tests; the tests that exercise the REAL parsers' behaviour call these
# originals with a faked urllib instead.
_REAL_MEDIA = tn.default_media_jobs
# getattr: absent on the reviewed head 5178895e73 (point 6's seam is NEW);
# the alive tests then fail AT THE CALL, per-test, not at import.
_REAL_ALIVE = getattr(tn, "default_alive", None)


@pytest.fixture(autouse=True)
def _quiet_take_node_readers(monkeypatch):
    """Every hermetic default: tn.default_* never reach a socket from this
    suite. Individual tests re-patch per their own refusal case."""
    monkeypatch.setattr(tn, "default_in_flight", lambda node, port: 0,
                        raising=False)
    monkeypatch.setattr(tn, "default_media_jobs", lambda node, port: [],
                        raising=False)
    monkeypatch.setattr(tn, "default_alive", lambda node, port: True,
                        raising=False)


def _idle(node, port):
    return 0


def _serving_media_on_n4():
    """The live 4-node fleet with the 4th unit a MEDIA image family (the
    way-BACK world: taking N4 back to coding)."""
    return base._serving(fourth_family="image", fourth_kind="image")


def _apply_probe_fakes(monkeypatch):
    """Everything a FULL confirmed apply would shell out to — stubbed."""
    from unittest.mock import MagicMock
    import subprocess
    monkeypatch.setattr(ct, "_apply_caps_declaration",
                        lambda tpl, force: {
                            "written": {}, "changed": False, "keys": [],
                            "declared": {}, "derived": None, "resolved": {},
                            "note": "kept"})
    monkeypatch.setattr(ct, "_provision_models",
                        lambda plan, **k: {"status": "ok", "provisioned": [],
                                           "note": "test"})
    monkeypatch.setattr(ct, "_http_get_default",
                        lambda _url, api_key=None: json.dumps({"data": []}))
    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **k: MagicMock(returncode=0, stderr="",
                                                  stdout=""))


# ── point 1 — the preview tells the truth about a media node ────────────────

def test_preview_of_a_media_unit_asks_the_real_readers(live_flash_media,
                                                       monkeypatch):
    """RED on 5178895e73: apply_template's first check_take_node carried NO
    media_jobs, so a media unit was refused with media_jobs_unreadable on
    every preview — the way BACK never even reached a stop."""
    asked = []
    monkeypatch.setattr(tn, "default_media_jobs",
                        lambda node, port: asked.append((node, port)) or [])
    res = ct.apply_template("4node-coding", take_node=N4)
    assert res["status"] == "preview", (res.get("note"), res.get("errors"))
    assert asked and asked[0] == (N4, 8003), "guard 8 must have ASKED the " \
        "job store of the media unit, not assumed it unreadable"


def test_a_busy_media_unit_previews_as_busy(live_flash_media, monkeypatch):
    """The preview is honest BOTH ways: an active job refuses the preview,
    naming the job — it never previews a media node as free on a guess."""
    monkeypatch.setattr(tn, "default_media_jobs",
                        lambda node, port: ["vid-9:in_progress"])
    res = ct.apply_template("4node-coding", take_node=N4)
    assert res["status"] == "blocked"
    assert res["take_node"]["reason"] == "media_jobs_active"
    assert "vid-9" in res["errors"][0]


def test_media_unit_goes_there_and_back_through_apply(live_flash_media,
                                                      monkeypatch):
    """THE round trip, apply_template with a media unit, faked full apply:
    (BACK) reclaim the coding 4th… first the THERE: 4node-coding (4th coding)
    apply with take_node=N4 stops the media unit and resolves; then
    4node-media-image with take_node=N4 puts the media family back.
    RED on 5178895e73: the first leg died in point-1's guard."""
    _apply_probe_fakes(monkeypatch)
    serving = json.loads((live_flash_media / "serving.json").read_text())
    monkeypatch.setattr(tn, "default_resume", lambda unit, echo=print: True)

    def reclaim_there(node, **kw):
        return base._reclaim_ok(node, serving, kw)
    r1 = ct.apply_template("4node-coding", confirm=True, take_node=N4,
                           _reclaim=reclaim_there)
    assert r1["success"] is True, r1
    assert r1["steps"][0]["step"] == "take-node"
    # media record is gone; coding took N4
    assert N4 not in ct._existing_serving_units() or \
        all(u.get("kind") != "image" for u in
            (ct._load_serving().get("units") or []))

    # BACK: the media unit on N4 again (serving now writes the coding 4th
    # by the apply above; simulate the later state directly).
    served = ct._load_serving()
    for u in served["units"]:
        if N4 in (u.get("nodes") or []):
            u["kind"] = "image"
            u["family"] = "image"
    ct.write_json(ct.SERVING_JSON, served, backup=False)
    serving2 = ct._load_serving()

    def reclaim_back(node, **kw):
        return base._reclaim_ok(node, serving2, kw)
    r2 = ct.apply_template("4node-media-image", confirm=True, take_node=N4,
                           _reclaim=reclaim_back)
    assert r2["success"] is True, r2
    assert r2["steps"][0]["step"] == "take-node"


@pytest.fixture
def live_flash_media(live_flash_next, monkeypatch):
    """The base apply fixture, with the 4th serving record a media unit."""
    served = json.loads((live_flash_next / "serving.json").read_text())
    served["units"][-1].update({"family": "image", "kind": "image"})
    ct.write_json(ct.SERVING_JSON, served, backup=False)
    return live_flash_next


# ── point 2a — the placement gate runs BEFORE the stop ──────────────────────

def test_refuses_before_the_stop_when_the_post_reclaim_plan_is_bad(
        live_flash_next, monkeypatch):
    """RED on 5178895e73: without the pre-stop gate the reclaim ran FIRST,
    the plan then refused, and the node stayed DOWN with its record gone.
    Here a broken resolve must stop NOTHING."""
    def bad_resolve(*a, **k):
        raise ti.TemplateIntentError("no available worker nodes")
    monkeypatch.setattr(ct, "_resolve", bad_resolve)
    called = []

    def never_reclaim(*a, **k):
        called.append(1)
        raise AssertionError("the reclaim must never run")
    res = ct.apply_template("4node-coding", confirm=True, take_node=N4,
                            _reclaim=never_reclaim)
    assert res["status"] == "blocked"
    assert called == []
    assert N4 in ct._existing_serving_units()      # record untouched


# ── point 2b — every exit after a reclaim puts the unit back ────────────────

def test_blocked_after_the_reclaim_restores_record_and_reruns_unit(
        live_flash_next, monkeypatch):
    """Reclaim OK, then the FULL gate blocks: the record must be back in
    serving.json and the unit re-run. Red on 5178895e73 (that exit left
    the node down with no record)."""
    resumed = []
    monkeypatch.setattr(tn, "default_resume",
                        lambda unit, echo=print: resumed.append(unit) or True)
    ok_reclaims = 0

    def reclaim_then_gate_blocks(node, **kw):
        nonlocal ok_reclaims
        ok_reclaims += 1
        r = base._reclaim_ok(node, json.loads(
            (live_flash_next / "serving.json").read_text()), kw)
        return r

    calls = {"n": 0}

    def fake_validate(template_name, structural_only=False):
        calls["n"] += 1
        if structural_only or calls["n"] == 1:
            return {"ok": True, "structural": {"ok": True, "errors": []},
                    "placement": {"errors": []}}
        return {"ok": False,
                "structural": {"ok": True, "errors": []},
                "placement": {"errors": ["placement layer says NO"]}}
    monkeypatch.setattr(ct, "validate_template", fake_validate)
    res = ct.apply_template("4node-coding", confirm=True, take_node=N4,
                            _reclaim=reclaim_then_gate_blocks)
    assert ok_reclaims == 1
    assert res["status"] == "blocked"
    # the undo actually undid: record back on disk, unit re-run
    assert N4 in ct._existing_serving_units()
    assert resumed and resumed[0].get("resume_cmd"), \
        "the plan's OWN unit record (with resume_cmd) is what a rollback runs"
    assert res["take_node_undo"]["unit_rerun"] is True
    assert res["take_node_undo"]["record_restored"] is True


def test_apply_failure_after_the_snapshot_restores_record_and_unit(
        live_flash_next, monkeypatch):
    """The snapshot is taken AFTER the reclaim dropped the record, so a
    restore alone leaves a running unit that no hscc path can see."""
    _apply_probe_fakes(monkeypatch)
    before = json.loads((live_flash_next / "serving.json").read_text())
    resumed = []
    monkeypatch.setattr(tn, "default_resume",
                        lambda unit, echo=print: resumed.append(unit) or True)

    def boom(plan, **k):
        raise RuntimeError("provision broke")
    monkeypatch.setattr(ct, "_provision_models", boom)
    res = ct.apply_template(
        "4node-coding", confirm=True, take_node=N4,
        _reclaim=lambda node, **kw: base._reclaim_ok(node, before, kw))
    assert res["success"] is False and res["rolled_back"] is True
    after = json.loads((live_flash_next / "serving.json").read_text())
    by_id = lambda d: sorted(d["units"], key=lambda u: str(u["id"]))
    assert by_id(after) == by_id(before)
    assert len(resumed) == 1
    assert res["steps"][-1]["step"] == "take-node-rollback"
    assert res["steps"][-1]["status"] == "ok"


# ── point 3 — a failed stop re-runs the unit and names the state ────────────

def _failed_stop(runs):
    def stop(units, echo=print):
        return {"ok": False, "units": [{"unit_id": u["unit_id"], "ok": False}
                                       for u in units]}
    return stop


def test_failed_stop_re_runs_the_unit_and_names_the_node_state():
    """RED on 5178895e73: stop_failed refused and did NOTHING while the
    unit might be half down — the docstring's re-run promise never fired.
    The old test test_a_failed_stop_never_removes_the_record pinned the
    opposite (rolled_back False); it is updated alongside."""
    resumed = []

    def resume(unit, echo=print):
        resumed.append(unit)
        return True

    serving = base._serving()
    r = tn.reclaim(N4, reserved=serving, write_serving=lambda u: None,
                   plan_reader=base._plan(serving), stop=_failed_stop(None),
                   inflight=_idle, resume=resume)
    assert r["reason"] == "stop_failed"
    assert r["rolled_back"] is True
    assert r["node_state"] == "unconfirmed"
    assert resumed and resumed[0]["unit_id"] == \
        "family-coding-hibrid48-4-8003"
    assert "UNCONFIRMED" in r["lines"][-1]


def test_failed_stop_that_raises_also_recovers():
    """stop() RAISING is the same hazard, and the recovery is the same."""
    def stop(units, echo=print):
        raise RuntimeError("sparkrun died mid-stop")
    serving = base._serving()
    r = tn.reclaim(N4, reserved=serving, write_serving=lambda u: None,
                   plan_reader=base._plan(serving), stop=stop,
                   inflight=_idle,
                   resume=lambda unit, echo=print: True)
    assert r["reason"] == "stop_failed"
    assert r["rolled_back"] is True
    assert "recovery" in r["lines"][-1] or "UNCONFIRMED" in r["lines"][-1]


# ── point 4 — the rollback uses the reclaim's OWN resume seam ───────────────

def test_record_removal_failure_resumes_via_the_resume_seam():
    """RED on 5178895e73: _rollback ignored the argument and called
    default_resume, so an injected seam was never reached. Now the
    PLAN's own unit record must arrive at the injected resume."""
    seen = []

    def resume(unit, echo=print):
        seen.append(unit)
        return True

    def write_serving(unit_id):
        raise OSError("disk full")

    serving = base._serving()
    r = tn.reclaim(N4, reserved=serving, write_serving=write_serving,
                   plan_reader=base._plan(serving),
                   stop=base._stop_ok([]), inflight=_idle, resume=resume)
    assert r["reason"] == "write_failed"
    assert r["rolled_back"] is True
    assert len(seen) == 1
    assert seen[0]["unit_id"] == "family-coding-hibrid48-4-8003"
    assert seen[0]["resume_cmd"] == ["sparkrun", "run", "--recipe",
                                     "hibrid48.yaml"]


# ── point 5 — only TERMINAL statuses are idle; the lists are pinned equal ──

class _Resp:
    status = 200

    def __init__(self, body):
        self._b = body.encode() if isinstance(body, str) else body

    def read(self, n=None):
        return self._b if n is None else self._b[:n]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _fake_urlopen(payload):
    def opener(url, timeout=None):
        return _Resp(json.dumps(payload))
    return opener


def test_unknown_job_status_counts_as_active(monkeypatch):
    """RED on 5178895e73: an unseen word ("processing") matched NO active
    word and the render was ruled idle — the exact failure guard 8 exists
    for. The inverted rule makes it active."""
    monkeypatch.setattr(tn.urllib.request, "urlopen",
                        _fake_urlopen({"data": [{"id": "v1",
                                                "status": "processing"}]}))
    assert _REAL_MEDIA("n", 1) == ["v1:processing"]


def test_missing_job_status_counts_as_active(monkeypatch):
    monkeypatch.setattr(tn.urllib.request, "urlopen",
                        _fake_urlopen({"data": [{"id": "v2"}]}))
    assert _REAL_MEDIA("n", 1) == ["v2:?"]


def test_terminal_job_statuses_are_the_only_idle_ones(monkeypatch):
    payload = {"data": [{"id": f"v{i}", "status": s} for i, s in enumerate(
        tn._TERMINAL_JOB_STATES)]}
    monkeypatch.setattr(tn.urllib.request, "urlopen", _fake_urlopen(payload))
    assert _REAL_MEDIA("n", 1) == []


def _plugin_terminal():
    """The video_gen plugin's OWN _TERMINAL frozenset, read as source (no
    import: the plugin module drags the openai/httpx runtime in)."""
    path = os.path.join(ROOT, "install", "hscc-plugins", "video_gen",
                        "openai_compat", "__init__.py")
    tree = ast.parse(open(path, encoding="utf-8").read())
    for node in tree.body:
        if isinstance(node, ast.Assign) and \
                any(getattr(t, "id", "") == "_TERMINAL" for t in node.targets):
            call = node.value
            assert getattr(call.func, "id", None) == "frozenset" or \
                getattr(call.func, "attr", None) == "frozenset"
            return frozenset(e.value for e in call.args[0].elts)
    raise AssertionError("no _TERMINAL in the video_gen plugin")


def test_terminal_lists_are_equal():
    """The pin the review demanded: take_node's idle-set and the plugin's
    _TERMINAL are the SAME words, or the guard and the poller disagree."""
    assert tn._TERMINAL_JOB_STATES == _plugin_terminal()


# ── point 6 — survivors must ANSWER, not exist ─────────────────────────────

def test_dead_survivor_blocks_the_reclaim():
    """RED on 5178895e73 (TypeError — no alive seam). Two coding records,
    one server dead: the reclaim of the working one would leave zero."""
    r = tn.check_take_node(N4, reserved=base._serving(), inflight=_idle,
                           alive=lambda node, port: False)
    assert r["reason"] == "no_healthy_survivor"
    assert "NONE answers" in r["lines"][0]


def test_at_least_one_answering_survivor_passes():
    r = tn.check_take_node(N4, reserved=base._serving(), inflight=_idle,
                           alive=lambda node, port: node == N2)
    assert r["verdict"] == tn.TAKE_OK
    assert r["survivors"] == ["family-coding-hibrid48-2-8001"]


def test_default_alive_asks_metrics_then_models(monkeypatch):
    """The default probe: /metrics refused, /v1/models answered -> alive."""
    seen = []

    def opener(url, timeout=None):
        seen.append(url)
        if url.endswith("/metrics"):
            raise OSError("connection refused")
        return _Resp("{}")
    monkeypatch.setattr(tn.urllib.request, "urlopen", opener)
    assert _REAL_ALIVE("n", 8001) is True
    assert [u.rsplit("/", 1)[-1] for u in seen] == ["metrics", "models"]

    def none_opener(url, timeout=None):
        raise OSError("down")
    monkeypatch.setattr(tn.urllib.request, "urlopen", none_opener)
    assert _REAL_ALIVE("n", 8001) is False


# ── point 7 — the image way back: GET /v1/videos IS served ─────────────────

def test_image_unit_empty_job_page_rules_idle(monkeypatch):
    """v0.5.22 registers the /v1/videos router UNCONDITIONALLY
    (http_server.py:465 — see the guard-8 comment), so an IMAGE unit
    answers 200 + an empty data page. That must parse as IDLE — the
    guard must not refuse the way back for want of a route. (No
    behaviour change was owed: the review premise of a missing route
    failed against the pinned source; this test pins the measured
    server truth instead.)"""
    monkeypatch.setattr(tn.urllib.request, "urlopen",
                        _fake_urlopen({"data": [], "object": "list"}))
    assert _REAL_MEDIA("n", 1) == []


def test_image_unit_way_back_via_the_default_reader():
    """Guard 8 WITH THE REAL default_media_jobs parser on an image unit:
    an empty page passes the full guard ladder end to end."""
    serving = _serving_media_on_n4()

    def reader(url, timeout=None):
        import json as _json

        class R:
            status = 200

            def read(self_inner, n=None):
                return _json.dumps({"data": []}).encode()

            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *exc):
                return False
        return R()
    from unittest import mock
    with mock.patch("urllib.request.urlopen", reader):
        r = tn.check_take_node(N4, reserved=serving, inflight=_idle,
                               media_jobs=_REAL_MEDIA)
    assert r["verdict"] == tn.TAKE_OK
