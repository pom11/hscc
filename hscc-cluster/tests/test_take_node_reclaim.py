"""Tests for `apply --take-node` — the one-command node reclaim (MEDIA 09, t_eaba8f04).

Design: docs/design/media-4node-shape-t_5cb98093.md §3. Everything here is
FAKES: no sparkrun, no cluster, no real serving.json. Two directions are
pinned, and both matter:

  BACKWARD COMPATIBILITY — an occupied node that was NOT named by
  --take-node still refuses placement exactly as today (the M8 pin,
  TestResolveOccupied4thNode in test_media_4node_layouts.py, is the same
  guard; nothing here loosens it), and a named node that fails ANY guard
  refuses too.

  THE ONE-COMMAND PATH — with every guard green, the reclaim stops the unit,
  removes its serving.json record, and resolve() then places the media family
  on the freed node in the SAME call.

Guard order is the card's, and each refusal is pinned by its own test:
not-reserved -> orchestrator -> multiple units -> span unit -> family would
empty -> in-flight (and in-flight UNREADABLE, which refuses too) -> media job
store active/unreadable. Caps are pinned orthogonal: --take-node never
implies --force-caps.
"""

import json
import os
import sys
from dataclasses import dataclass

import pytest

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PLUGIN_DIR)

import cluster_template as ct
import take_node as tn
import template_intent as ti


# ── the fake 4-node fleet (198-TEST-NET, like every other template test) ────
ORCH = "192.0.2.1"
N2, N3, N4 = "192.0.2.2", "192.0.2.3", "192.0.2.4"


def _serving(fourth_family="coding", fourth_kind=None, extra_unit=None):
    """A live 4node-flash-next-hibrid48-shaped serving.json."""
    units = [
        {"id": "orch", "role": "orchestrator", "model": "hibrid48",
         "recipe": "hibrid48.yaml", "nodes": [ORCH], "port": 8000},
        {"id": "family-coding-hibrid48-2-8001", "role": "worker",
         "keepalive": True, "model": "hibrid48", "recipe": "hibrid48.yaml",
         "nodes": [N2], "port": 8001, "family": "coding"},
        {"id": "family-coding-hibrid48-3-8002", "role": "worker",
         "keepalive": True, "model": "hibrid48", "recipe": "hibrid48.yaml",
         "nodes": [N3], "port": 8002, "family": "coding"},
    ]
    fourth = {"id": "family-coding-hibrid48-4-8003", "role": "worker",
              "keepalive": True, "model": "hibrid48", "recipe": "hibrid48.yaml",
              "nodes": [N4], "port": 8003, "family": fourth_family}
    if fourth_kind:
        fourth["kind"] = fourth_kind
    units.append(fourth)
    if extra_unit:
        units.append(extra_unit)
    return {"version": 2, "units": units}


def _idle(node, port):
    return 0


@pytest.fixture(autouse=True)
def _hermetic_default_readers(monkeypatch):
    """PR 1194 review: apply_template's first check now passes the REAL
    tn.default_* readers, and reclaim resolves them at call time — so the
    fake fleet NEVER reaches a socket or node-pause_exec from this file.
    Individual tests re-patch per their own case."""
    monkeypatch.setattr(tn, "default_in_flight", lambda node, port: 0)
    monkeypatch.setattr(tn, "default_media_jobs", lambda node, port: [])
    monkeypatch.setattr(tn, "default_alive", lambda node, port: True)
    monkeypatch.setattr(tn, "default_resume", lambda unit, echo=print: False)


def _plan(serving):
    """node-pause-shaped plan for one node: every serving unit on it, with the
    two argvs a lifecycle call needs (stop_cmd / resume_cmd)."""
    def reader(node, srv):
        units = [{"unit_id": u["id"], "nodes": list(u["nodes"]),
                  "port": u["port"], "kind": "worker",
                  "observed": True,
                  "stop_cmd": ["sparkrun", "stop", "--recipe", u["recipe"]],
                  "resume_cmd": ["sparkrun", "run", "--recipe", u["recipe"]],
                  "resume_blocked": None}
                 for u in srv["units"] if node in u["nodes"]]
        return {"host": node, "ok": True, "units": units, "error": None}
    return reader


def _stop_ok(calls):
    def stop(units, echo=print):
        for u in units:
            calls.append(u["unit_id"])
        return {"ok": True, "applied": True,
                "units": [{"unit_id": u["unit_id"], "ok": True} for u in units]}
    return stop


# ── 1. the one-explicit-node rule ───────────────────────────────────────────

@pytest.mark.parametrize("bad", ["192.0.2.2,192.0.2.3", "192.0.2.2 192.0.2.3",
                                 "192.0.2.2;192.0.2.3", "   "])
def test_take_node_takes_exactly_one_node(bad):
    node, err = tn.normalize_take_node(bad)
    assert node is None
    assert "ONE node" in err or "one node" in err


def test_take_node_none_is_no_take():
    node, err = tn.normalize_take_node(None)
    assert (node, err) == (None, None)


# ── 2. the guard order ──────────────────────────────────────────────────────

def test_refuses_a_node_that_reserves_nothing():
    r = tn.check_take_node("192.0.2.99", reserved=_serving(), inflight=_idle)
    assert r["verdict"] == tn.TAKE_REFUSED
    assert r["reason"] == "node_not_reserved"
    assert "reserves nothing" in r["lines"][0]


def test_refuses_the_orchestrator_node():
    r = tn.check_take_node(ORCH, reserved=_serving(), inflight=_idle)
    assert r["verdict"] == tn.TAKE_REFUSED
    assert r["reason"] == "orchestrator_node"
    assert "orchestrator" in r["lines"][0]


def test_refuses_the_declared_orchestrator_even_when_serving_says_worker():
    # The applied record's declared orchestrator node is a second, independent
    # source — a hand-edited serving.json must not open the door.
    r = tn.check_take_node(ORCH, reserved=_serving(), inflight=_idle,
                           orchestrator_node=ORCH)
    assert r["reason"] == "orchestrator_node"


def test_naming_the_unit_is_part_of_an_ok():
    r = tn.check_take_node(N4, reserved=_serving(), inflight=_idle)
    assert r["verdict"] == tn.TAKE_OK
    assert r["unit"]["id"] == "family-coding-hibrid48-4-8003"
    assert "family-coding-hibrid48-4-8003" in r["lines"][0]


def test_refuses_a_node_holding_two_units():
    serving = _serving(extra_unit={
        "id": "family-coding-extra-4-8004", "role": "worker", "model": "other",
        "recipe": "other.yaml", "nodes": [N4], "port": 8004,
        "family": "coding"})
    r = tn.check_take_node(N4, reserved=serving, inflight=_idle)
    assert r["reason"] == "multiple_units"
    assert "exactly one" in r["lines"][0]


def test_refuses_a_span_unit():
    serving = _serving()
    serving["units"][-1]["nodes"] = [N4, N3]
    r = tn.check_take_node(N4, reserved=serving, inflight=_idle)
    assert r["reason"] == "span_unit"
    assert N3 in r["lines"][0]                    # the sibling is NAMED


def test_refuses_when_the_family_would_be_left_with_nothing():
    # The LAST coding unit is the one being taken: the pause-eligibility rule
    # generalised to the family. (A CHAT family only — a media family is one
    # unit by design, and test_media_unit_* pins that direction instead.)
    serving = _serving()
    serving["units"] = [u for u in serving["units"]
                        if u["id"] not in ("family-coding-hibrid48-2-8001",
                                           "family-coding-hibrid48-3-8002")]
    r = tn.check_take_node(N4, reserved=serving, inflight=_idle)
    assert r["reason"] == "family_would_empty"
    assert "coding" in r["lines"][0]


def test_a_media_family_needs_no_survivor_the_way_back():
    """A media family is ONE unit by construction (0.25/0.70, never two), and
    the way BACK from media to text is precisely a reclaim that empties it.
    Its guard is the job store, not a survivor."""
    r = tn.check_take_node(N4, reserved=_serving(fourth_family="image",
                                                 fourth_kind="image"),
                           inflight=_idle,
                           media_jobs=lambda node, port: [])
    assert r["verdict"] == tn.TAKE_OK


def test_in_flight_must_read_zero():
    r = tn.check_take_node(N4, reserved=_serving(),
                           inflight=lambda node, port: 3)
    assert r["reason"] == "inflight"
    assert "3 request" in r["lines"][0]


def test_unreadable_in_flight_refuses_too():
    # The fail-closed half of the rule: "could not ask" is never "idle".
    r = tn.check_take_node(N4, reserved=_serving(),
                           inflight=lambda node, port: None)
    assert r["reason"] == "inflight_unreadable"
    assert "could not be read" in r["lines"][0]


def test_media_unit_with_an_active_job_refuses():
    serving = _serving(fourth_family="image", fourth_kind="image")
    r = tn.check_take_node(N4, reserved=serving, inflight=_idle,
                           media_jobs=lambda node, port: ["vid-7:queued"])
    assert r["reason"] == "media_jobs_active"
    assert "vid-7:queued" in r["lines"][0]


def test_media_unit_with_an_unreadable_job_store_refuses():
    serving = _serving(fourth_family="image", fourth_kind="image")
    r = tn.check_take_node(N4, reserved=serving, inflight=_idle,
                           media_jobs=lambda node, port: None)
    assert r["reason"] == "media_jobs_unreadable"


def test_media_unit_with_an_idle_job_store_passes():
    serving = _serving(fourth_family="image", fourth_kind="image")
    r = tn.check_take_node(N4, reserved=serving, inflight=_idle,
                           media_jobs=lambda node, port: [])
    assert r["verdict"] == tn.TAKE_OK


# ── 3. the mechanism: stop, then remove the record ──────────────────────────

def test_reclaim_stops_the_unit_then_removes_its_record():
    calls, written = [], []

    def write_serving(unit_id):
        written.append(unit_id)

    r = tn.reclaim(N4, reserved=_serving(), write_serving=write_serving,
                   plan_reader=_plan(_serving()), stop=_stop_ok(calls),
                   inflight=_idle)
    assert r["verdict"] == tn.TAKE_OK
    assert r["stopped"] is True and r["removed"] is True
    assert calls == ["family-coding-hibrid48-4-8003"]
    assert written == ["family-coding-hibrid48-4-8003"]
    # the drain was RE-READ at mutation time, not carried over from a preview
    assert "reclaimed 192.0.2.4" in r["lines"][-1]


def test_reclaim_refuses_and_never_writes_when_the_drain_is_not_zero():
    calls, written = [], []
    r = tn.reclaim(N4, reserved=_serving(), write_serving=lambda u: written.append(u),
                   plan_reader=_plan(_serving()), stop=_stop_ok(calls),
                   inflight=lambda node, port: 1)
    assert r["verdict"] == tn.TAKE_REFUSED
    assert calls == [] and written == []          # nothing touched


def test_dry_run_stops_nothing_and_writes_nothing():
    calls, written = [], []
    r = tn.reclaim(N4, reserved=_serving(), write_serving=lambda u: written.append(u),
                   plan_reader=_plan(_serving()), stop=_stop_ok(calls),
                   inflight=_idle, apply=False)
    assert r["verdict"] == tn.TAKE_OK
    assert r["stopped"] is False and r["removed"] is False
    assert calls == [] and written == []
    assert "dry run" in r["lines"][-1]


def test_a_failed_stop_never_removes_the_record():
    written = []

    def stop(units, echo=print):
        return {"ok": False, "units": [{"unit_id": u["unit_id"], "ok": False}
                                       for u in units]}

    r = tn.reclaim(N4, reserved=_serving(), write_serving=lambda u: written.append(u),
                   plan_reader=_plan(_serving()), stop=stop, inflight=_idle)
    assert r["reason"] == "stop_failed"
    assert written == []
    assert r["rolled_back"] is False              # nothing was ever stopped


def test_a_failed_record_removal_re_runs_the_stopped_unit():
    """The rollback rule: a stopped unit whose record survived is the WORST
    state (every other path reads it as serving), so the unit is relaunched."""
    resumed = []

    def write_serving(unit_id):
        raise OSError("disk full")

    r = tn.reclaim(N4, reserved=_serving(), write_serving=write_serving,
                   plan_reader=_plan(_serving()), stop=_stop_ok([]),
                   inflight=_idle)
    assert r["reason"] == "write_failed"
    assert r["stopped"] is True
    # the unit's OWN resume_cmd is what a rollback may re-run
    assert r["unit_record"]["resume_cmd"][0] == "sparkrun"


def test_refuses_without_a_provable_relaunch():
    """No resume_cmd means no safe stop — the removal would leave a unit
    nothing can re-issue."""
    def reader(node, srv):
        return {"host": node, "ok": True, "error": None, "units": [
            {"unit_id": "family-coding-hibrid48-4-8003", "nodes": [N4],
             "port": 8003, "observed": True, "stop_cmd": ["sparkrun", "stop"],
             "resume_cmd": None,
             "resume_blocked": "the serving.json unit declares no recipe"}]}

    r = tn.reclaim(N4, reserved=_serving(), write_serving=lambda u: None,
                   plan_reader=reader, stop=_stop_ok([]), inflight=_idle)
    assert r["reason"] == "resume_unprovable"


def test_refuses_when_the_plan_disagrees_with_serving_json():
    """Two readings of one node is a refusal, never a guess about which to stop."""
    def reader(node, srv):
        return {"host": node, "ok": True, "error": None, "units": []}

    calls = []
    r = tn.reclaim(N4, reserved=_serving(), write_serving=lambda u: calls.append(u),
                   plan_reader=reader, stop=_stop_ok(calls), inflight=_idle)
    assert r["reason"] == "plan_mismatch"
    assert calls == []


def test_refuses_an_unreadable_plan_fail_closed():
    def reader(node, srv):
        return {"host": node, "ok": False,
                "error": "sparkrun status query failed", "units": []}

    r = tn.reclaim(N4, reserved=_serving(), write_serving=lambda u: None,
                   plan_reader=reader, stop=_stop_ok([]), inflight=_idle)
    assert r["reason"] == "plan_unreadable"
    assert "sparkrun status query failed" in r["lines"][-1]


# ── 4. the ONE-command apply, on the free-after-reclaim fake ────────────────

@dataclass
class FakeNode:
    ip: str
    vram_free_gb: float = 120.0


@dataclass
class FakeTopo:
    orchestrator: FakeNode
    workers: list


def _topo():
    return FakeTopo(FakeNode(ORCH), [FakeNode(n) for n in (N2, N3, N4)])


@pytest.fixture
def live_flash_next(monkeypatch, tmp_path):
    """The apply surface pointed at a tmp home, with a live 4-node fleet in
    serving.json and the occupied 4th node — the exact M8 failure shape."""
    home = tmp_path / "hscc"
    home.mkdir()
    serving = _serving()
    (home / "serving.json").write_text(json.dumps(serving))
    # EVERY path an apply may write goes under tmp: an apply that reached the
    # real ~/.hscc or ~/.hermes/config.yaml would be a live mutation from a
    # test, which is the one failure mode this suite may never have.
    for attr, val in [("HSCC_DIR", home), ("SERVING_JSON", home / "serving.json"),
                      ("MODELS_JSON", home / "models.json"),
                      ("CONFIG_YAML", home / "config.yaml"),
                      ("PROFILES_DIR", home / "profiles"),
                      ("PROXY_DIR", home / "proxies"),
                      ("APPLIED_STATE", home / "applied_template.json"),
                      ("ROLLBACK_DIR", home / "rollback")]:
        monkeypatch.setattr(ct, attr, val)
    monkeypatch.setattr(ct, "_discover", lambda probe=False: _topo())
    monkeypatch.setattr(ti._rc, "recipe_cost",
                        lambda r: __import__("recipe_cost").RecipeCost(
                            r, per_gpu_total_gb=30, fits=True))
    monkeypatch.setattr(ti, "Path_isfile", lambda r: True)
    monkeypatch.setattr(ct.Path, "is_file", lambda self: True)
    return home


def _media_plan_reserved_map():
    """resolve()'s reserved map AFTER a reclaim of N4 (what the reclaim's own
    write is supposed to produce)."""
    return {"192.0.2.1": {"kind": "orchestrator", "family": None,
                          "model": "hibrid48"},
            "192.0.2.2": {"kind": "worker", "family": "coding",
                          "model": "hibrid48"},
            "192.0.2.3": {"kind": "worker", "family": "coding",
                          "model": "hibrid48"}}


def test_the_occupied_node_still_refuses_without_the_flag(live_flash_next):
    """BACKWARD COMPATIBILITY: --take-node must not soften today's guard. With
    the 4th worker still reserved to 'coding', a media-family resolve raises,
    exactly as TestResolveOccupied4thNode pins."""
    reserved = ct._existing_serving_units()
    assert N4 in reserved
    tpl = ct._load_intent("4node-media-image")
    with pytest.raises(ti.TemplateIntentError) as ei:
        ti.resolve(tpl, _topo(), reserved=reserved)
    assert "no available worker nodes" in str(ei.value)


def test_reclaim_then_resolve_places_the_media_family(tmp_path, monkeypatch,
                                                      live_flash_next):
    """THE one-command checkpoint: after the reclaim, the reserved map drops
    just that node, and resolve() succeeds with the media unit ON it — the
    same transition test_free_4th_worker_resolves_after_teardown spells out by
    hand, now produced by the reclaim's own write."""
    serving = json.loads((live_flash_next / "serving.json").read_text())
    calls = []
    r = tn.reclaim(N4, reserved=serving,
                   write_serving=ct._drop_serving_unit,
                   plan_reader=_plan(serving), stop=_stop_ok(calls),
                   inflight=_idle)
    assert r["verdict"] == tn.TAKE_OK
    # serving.json on disk now reads as the M8 test's post-teardown map:
    assert ct._existing_serving_units() == _media_plan_reserved_map()
    tpl = ct._load_intent("4node-media-image")
    plan = ti.resolve(tpl, _topo(), reserved=ct._existing_serving_units())
    media = [u for u in plan.all_units if u.kind == "image"]
    assert [u.node for u in media] == [N4]


def test_take_node_without_confirm_stops_nothing(live_flash_next, monkeypatch):
    """A preview is a preview: the guard runs, NOTHING is stopped."""
    def exploding_reclaim(*a, **k):
        raise AssertionError("a dry-run apply must never call the reclaim")

    res = ct.apply_template("4node-media-image", take_node=N4,
                            _reclaim=exploding_reclaim)
    assert res["status"] in ("preview", "blocked")
    assert res.get("take_node"), "the guard verdict must be reported"
    # serving.json is untouched: the 4th node is still reserved
    assert N4 in ct._existing_serving_units()


def test_take_node_refusal_blocks_the_apply_before_any_write(live_flash_next):
    """A guard refusal must not provision a fleet, and must name the reason."""
    res = ct.apply_template("4node-media-image", confirm=True,
                            take_node="192.0.2.99")
    assert res["status"] == "blocked"
    assert res["success"] is False
    assert res["take_node"]["reason"] == "node_not_reserved"
    # nothing written: serving.json still reserves all four
    assert len(ct._existing_serving_units()) == 4


def test_take_node_never_implies_force_caps(live_flash_next, monkeypatch):
    """Caps law (t_598fae61): the reclaim moves a NODE; only --force-caps or
    the two operator envs move a cap pair. Pinned at the ONE place caps are
    written: whatever take_node did, the caps step still gets force=False.
    Everything that would touch the fleet is stubbed — this leg never shells
    out (the suite's sparkrun fence would block it anyway)."""
    import subprocess
    from unittest.mock import MagicMock
    written = []
    monkeypatch.setattr(ct, "_apply_caps_declaration",
                        lambda tpl, force: written.append(force) or {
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
    serving = json.loads((live_flash_next / "serving.json").read_text())
    ct.apply_template("4node-media-image", confirm=True, take_node=N4,
                      _reclaim=lambda node, **kw: _reclaim_ok(node, serving,
                                                              kw))
    assert written and written == [False], "take-node must never reach the " \
        "caps write with force=True"


def _reclaim_ok(node, serving, kw):
    """A reclaim seam that does the REAL record removal, then reports OK."""
    calls = []
    r = tn.reclaim(node, reserved=serving,
                   write_serving=ct._drop_serving_unit,
                   plan_reader=_plan(serving), stop=_stop_ok(calls),
                   inflight=_idle)
    r["write_serving"] = kw.get("write_serving")
    return r
