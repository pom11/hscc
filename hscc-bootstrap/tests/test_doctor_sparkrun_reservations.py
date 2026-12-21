"""Doctor coverage for stale sparkrun reservations (t_7dd19947, t_5f419e01,
t_1df8accd).

The defect: a killed sparkrun client leaves a reservation row whose owner pid
is dead, and the next launch fails "Execution resources are busy or require
reconciliation after an interrupted operation". These tests pin, with fakes
ONLY:

* a dead owner pid is NAMED with the machine whose ledger holds it (the
  original card's acceptance — and after RT-4 that machine is always the
  control host, so the name is always ``local``);
* an alive owner is reported live and left alone;
* nothing is deleted — no reconcile argv is ever issued — without the
  explicit ``--fix`` half (``release_stale``);
* an unanswered probe is an ERROR, never "no reservations" (the false-empty
  that would clear the way for a launch that then fails);
* the release path speaks ONLY through sparkrun's two documented
  coordination calls — never the sqlite file — and per owner.

RT-4 (t_1df8accd) removed the node leg, and the removal is pinned BOTH
ways: the module exposes no remote surface any more (attribute-level pin —
a re-added ssh door fails here), and the module never names the fleet
transport at all (grep-level pin). The reason is production evidence, not
taste: the node probe answered ``sparkrun CLI not found on this node`` on
all four DGX nodes, every doctor run, forever — the sparkrun client runs on
the control host, so nodes hold no ledger and no owner pids. A probe that
can never verify is noise, not coverage.

The local fake judges ``alive`` against THIS host's real process table
(``_local_pid_alive``): a seeded pid is dead/alive because this machine says
so, not because a fixture typed it. No test opens a socket, spawns a
process, imports real sparkrun, or touches any ledger. Fixture hosts are the
documented placeholders (192.0.2.x).
"""

import ast
import json
import os
import subprocess

import pytest

import doctor
import doctor_sparkrun_reservations as dsr

#: A fixture interpreter path: absolute, obviously not a real install, and
#: never a bare ``python``/``python3`` a PATH could resolve.
FIXTURE_SPARKRUN_PY = "/fixture/venvs/sparkrun/bin/python"


def _local_row(owner, resource, pid, alive):
    """One ledger row exactly as sparkrun's ``reservations()`` answers for
    a claim held by THIS host: the darwin/Linux identity shape of the
    control host, ``platform`` first-class.

    This is the incident's row type — a locally-spawned sparkrun client's
    claim, holding a ``host:`` resource but living in the gateway's ledger.
    """
    return {"owner": owner, "resource": resource,
            "process": {"pid": pid, "platform": "darwin", "created": "123"},
            "alive": alive}


def _probe_answer(rows):
    return json.dumps({"mode": "probe", "reservations": rows})


def _local_pid_alive(pid) -> bool:
    """The LOCAL process table, read the way a local sparkrun client sees it.

    Used ONLY to make a fake's ``alive`` honest: a row is dead here because
    this machine says so, not because a fixture declared it. (sparkrun's own
    compare is stricter — it also matches the identity — and it is
    sparkrun's, not ours: that is why the probe ships the compare rather
    than re-implementing one.)
    """
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True   # failed inspection is not proof of death
    except OSError:
        return True
    return True


def _dead_local_pid() -> int:
    """A pid THIS machine can currently prove is not a process.

    Scans down from a high pid rather than spawning-and-reaping, so the
    fixture itself never starts a process.
    """
    for cand in range(4_000_000, 4_000_000 - 500, -1):
        if not _local_pid_alive(cand):
            return cand
    raise AssertionError("no provably-dead local pid found — impossible host")


class FakeLocalLedger:
    """THE ledger (there is one), answered by a fake that never spawns.

    One probe, per-owner reconcile, a live owner that refuses. It receives
    an ARGV LIST (a probe is an exec), and ``alive`` is judged against THIS
    host's process table via ``_local_pid_alive`` — the same compare
    production sparkrun makes, made honestly here rather than typed into a
    fixture.
    """

    def __init__(self, rows=None, fail=False, reconcile_refuse=None):
        self.rows = rows if rows is not None else []
        self.fail = fail
        self.reconcile_refuse = reconcile_refuse
        self.commands = []

    def answer(self, argv, timeout):
        assert isinstance(argv, list), (
            f"the LOCAL runner got a {type(argv).__name__} — a command "
            f"string has no place in the only door left")
        assert argv[0] == "-c" and argv[1] == dsr._PROBE_PY, (
            "the probe must run the documented embedded payload, "
            "not a second implementation")
        mode, owner = argv[2], argv[3]
        self.commands.append((mode, owner, timeout))
        if self.fail:
            return {"ok": False, "stdout": "", "code": None,
                    "stderr": "hscc's sparkrun venv python is unresolvable"}
        if mode == "probe":
            rows = [{**r, "alive": _local_pid_alive(r["process"]["pid"])}
                    for r in self.rows]
            return {"ok": True, "stdout": _probe_answer(rows), "stderr": "",
                    "code": 0}
        live = {r["owner"] for r in self.rows
                if _local_pid_alive(r["process"]["pid"])}
        if owner in live:
            refuse = "The reservation owner is still alive"
        else:
            refuse = (self.reconcile_refuse or {}).get(owner)
        if refuse:
            return {"ok": True, "stdout": json.dumps(
                {"mode": mode, "owner": owner, "released": False,
                 "error": refuse}), "stderr": "", "code": 0}
        self.rows = [r for r in self.rows if r["owner"] != owner]
        return {"ok": True, "stdout": json.dumps(
            {"mode": mode, "owner": owner, "released": True}),
            "stderr": "", "code": 0}


def _clean_local():
    """A ledger that answered, and answered EMPTY.

    Stated at each call site rather than autoused, because "this leg was
    never asked" is exactly the state that must never read as clean.
    """
    return FakeLocalLedger(rows=[]).answer


# ── the payload contract ───────────────────────────────────────────────────

def test_argv_names_only_the_documented_sparkrun_calls():
    """The ledger is sparkrun's: the shipped python may name ONLY
    ``reservations`` / ``reconcile_reservation`` (+ config plumbing). No
    sqlite, no ledger file path, no SQL — hscc never opens the DB."""
    probe = dsr.local_argv(dsr.PROBE_MODE)[1]
    assert "from sparkrun.core.coordination import" in probe
    assert "reservations(root)" in probe
    for banned in ("sqlite", "operations", "DELETE", "PRAGMA", "SELECT"):
        assert banned not in probe, f"the probe reaches for {banned!r}"


def test_reconcile_argv_carries_one_owner_and_acknowledges():
    argv = dsr.local_argv(dsr.RECONCILE_MODE, "a1b2c3")
    assert "acknowledge_effects=True" in argv[1]
    assert argv[2:] == [dsr.RECONCILE_MODE, "a1b2c3"]


def test_probe_argv_carries_no_owner_and_reconcile_mode_branch_is_guarded():
    argv = dsr.local_argv(dsr.PROBE_MODE)
    assert argv[2:] == [dsr.PROBE_MODE, ""]
    assert "if mode=='probe'" in argv[1]


def test_non_hex_owner_is_refused_before_any_interpolation():
    with pytest.raises(ValueError):
        dsr.local_argv(dsr.RECONCILE_MODE, "x'; rm -rf /; #")


def test_unknown_mode_is_refused():
    with pytest.raises(ValueError):
        dsr.local_argv("drop-table", "")


# ── RT-4: the node leg stays dead ──────────────────────────────────────────

def test_module_exposes_no_remote_surface():
    """RT-4 removal pin, attribute level: the node transport, the remote
    command builder, and the per-host check are GONE. A re-added ssh door
    for a leg that can never answer fails here first."""
    for gone in ("remote_command", "check_host", "_default_ssh_factory",
                 "_resolve_factory", "_REMOTE_TEMPLATE", "_PROBE_PY_B64"):
        assert not hasattr(dsr, gone), f"the node leg crept back: {gone}"


def test_module_never_names_the_fleet_transport():
    """RT-4 removal pin, grep level: the module never imports clusterlib or
    builds a shell string for a remote host — checked structurally off the
    AST, so reworded prose cannot hide a re-added import."""
    tree = ast.parse(open(dsr.__file__, encoding="utf-8").read())
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imports.add(node.module or "")
    for banned in ("clusterlib", "sparkrun_bridge", "base64"):
        assert banned not in imports, f"{banned} came back — it only ever " \
            f"served the node leg"


def test_check_takes_no_hosts_argument():
    """The row's answer no longer depends on the fleet being resolvable, so
    it must not pretend to take one: ``check()`` has no positional hosts
    parameter and no ssh_factory."""
    import inspect
    sig = inspect.signature(dsr.check)
    assert "hosts" not in sig.parameters
    assert "ssh_factory" not in sig.parameters
    assert sig.parameters["local_runner"].kind is inspect.Parameter.KEYWORD_ONLY


# ── the report ─────────────────────────────────────────────────────────────

def test_dead_owner_is_stale_and_named():
    dead = _dead_local_pid()
    local = FakeLocalLedger(rows=[_local_row("de11", "host:192.0.2.10",
                                             dead, False)])
    rep = dsr.check_local(run=local.answer)
    assert rep["verdict"] == dsr.V_STALE
    assert rep["stale"] == [{"owner": "de11", "resource": "host:192.0.2.10",
                             "pid": dead, "platform": "darwin"}]
    assert [m for (m, _o, _t) in local.commands] == ["probe"]


def test_alive_owner_is_live_and_left_alone():
    local = FakeLocalLedger(rows=[_local_row("beef", "host:192.0.2.10",
                                             os.getpid(), True)])
    rep = dsr.check_local(run=local.answer)
    assert rep["verdict"] == dsr.V_LIVE
    assert not rep["stale"]
    # the probe issues exactly one command and it is a probe
    assert [m for (m, _o, _t) in local.commands] == ["probe"]


def test_empty_ledger_answers_clean_and_is_not_an_error():
    rep = dsr.check_local(run=FakeLocalLedger(rows=[]).answer)
    assert rep["verdict"] == dsr.V_OK


def test_unreadable_liveness_is_error_never_deletable():
    row = {"owner": "cafe", "resource": "host:192.0.2.10", "process": {}}
    local = FakeLocalLedger(rows=[row])
    # bypass the honest-alive rewrite: this row has no pid to judge
    def answer(argv, timeout):
        local.commands.append((argv[2], argv[3], timeout))
        return {"ok": True, "stdout": _probe_answer([row]), "stderr": "",
                "code": 0}
    rep = dsr.check_local(run=answer)
    assert rep["verdict"] == dsr.V_ERROR
    assert not rep["stale"]


def test_junk_answer_is_error_not_empty():
    def junk(argv, timeout):
        return {"ok": True, "stdout": "some banner line\n", "code": 0,
                "stderr": ""}
    rep = dsr.check_local(run=junk)
    assert rep["verdict"] == dsr.V_ERROR


def test_probe_answer_under_banner_lines_is_read():
    """Interpreter banner lines ride along; the script's JSON still parses."""
    def motd(argv, timeout):
        return {"ok": True, "stderr": "", "code": 0,
                "stdout": "Python 3.12.4\n" + _probe_answer([])}
    rep = dsr.check_local(run=motd)
    assert rep["verdict"] == dsr.V_OK


def test_probe_failure_is_error_never_empty():
    rep = dsr.check_local(run=FakeLocalLedger(fail=True).answer)
    assert rep["verdict"] == dsr.V_ERROR
    assert "unresolvable" in rep["error"]


# ── the doctor row ─────────────────────────────────────────────────────────

def test_row_names_the_dead_owner_on_local():
    """RT-4 acceptance: a dead owner is named, with the machine whose ledger
    holds it — and that is ALWAYS the control host now, no cluster hosts
    asked, no nodes consulted."""
    dead = _dead_local_pid()
    local = FakeLocalLedger(rows=[_local_row("de11", "host:192.0.2.10",
                                             dead, False),
                                  _local_row("f00d", "host:192.0.2.11",
                                             _dead_local_pid(), False)])
    res = dsr.check(local_runner=local.answer)
    assert res["ok"] is False and res["fatal"] is False
    assert (f"host:192.0.2.10 owner de11 pid {dead} on "
            f"{dsr.LOCAL_TARGET}") in res["detail"]
    assert "--fix" in res["fix"]


def test_row_green_when_only_live_owners():
    local = FakeLocalLedger(rows=[_local_row("beef", "host:192.0.2.10",
                                             os.getpid(), True)])
    res = dsr.check(local_runner=local.answer)
    assert res["ok"] is True
    assert "live" in res["detail"]


def test_row_green_when_ledger_empty():
    res = dsr.check(local_runner=_clean_local())
    assert res["ok"] is True
    assert "answered clean" in res["detail"]


def test_row_never_fatal_even_when_stale():
    dead = _dead_local_pid()
    local = FakeLocalLedger(rows=[_local_row("de11", "host:192.0.2.10",
                                             dead, False)])
    res = dsr.check(local_runner=local.answer)
    assert res["fatal"] is False


def test_unverifiable_row_is_error_never_pass():
    """The one way this row can now go UNVERIFIABLE is an unreadable
    control-host ledger — and that renders ok=False, naming the cause."""
    res = dsr.check(local_runner=FakeLocalLedger(fail=True).answer)
    assert res["ok"] is False
    assert "UNVERIFIABLE" in res["detail"] and "NOT verified" in res["detail"]


def test_probe_row_issues_no_reconcile():
    """Card acceptance, third bullet: nothing is deleted without the
    explicit flag. A plain check — even one that FINDS stale rows — never
    issues a reconcile."""
    dead = _dead_local_pid()
    local = FakeLocalLedger(rows=[_local_row("de11", "host:192.0.2.10",
                                             dead, False)])
    dsr.check(local_runner=local.answer)
    assert [m for (m, _o, _t) in local.commands] == ["probe"]


def test_unreadable_ledger_names_the_local_target():
    """A suite (or an install) that cannot read the venv gets an honest
    UNVERIFIABLE naming the local target — never a clean row built on a
    ledger nobody read."""
    res = dsr.check(local_runner=FakeLocalLedger(fail=True).answer)
    assert res["ok"] is False
    assert dsr.LOCAL_TARGET in res["detail"]


# ── the --fix half ─────────────────────────────────────────────────────────

def test_fix_releases_only_dead_owner_rows():
    dead = _dead_local_pid()
    local = FakeLocalLedger(rows=[_local_row("de11", "host:192.0.2.10",
                                             dead, False),
                                  _local_row("beef", "destination:ab",
                                             os.getpid(), True)])
    lines = dsr.release_stale(local_runner=local.answer)
    modes_owners = [(m, o) for (m, o, _t) in local.commands]
    assert modes_owners == [("probe", ""), ("reconcile", "de11")], \
        "one probe, then exactly the DEAD owner reconciled — never 'beef'"
    assert any("released owner de11" in ln for ln in lines)
    # the fake's own rows prove it: dead gone, live still there
    assert [r["owner"] for r in local.rows] == ["beef"]


def test_fix_lets_sparkrun_refuse_a_live_owner():
    """Even a wrongly-passed owner cannot be force-deleted: sparkrun's own
    guard answers, and we report LEFT rather than forcing."""
    local = FakeLocalLedger(
        rows=[_local_row("de11", "host:192.0.2.10", _dead_local_pid(),
                         False)],
        reconcile_refuse={"de11": "The reservation owner is still alive"})
    lines = dsr.release_stale(local_runner=local.answer)
    assert any("LEFT" in ln and "still alive" in ln for ln in lines)
    assert [r["owner"] for r in local.rows] == ["de11"]  # still there


def test_fix_never_touches_an_unanswered_probe():
    local = FakeLocalLedger(rows=[_local_row("de11", "host:192.0.2.10",
                                             _dead_local_pid(), False)],
                            fail=True)
    lines = dsr.release_stale(local_runner=local.answer)
    assert [m for (m, _o, _t) in local.commands] == ["probe"], \
        "a failed probe must not be followed by a reconcile"
    assert any("NOT touched" in ln for ln in lines)
    assert len(local.rows) == 1


def test_fix_on_clean_ledger_writes_nothing():
    local = FakeLocalLedger(rows=[_local_row("beef", "host:192.0.2.10",
                                             os.getpid(), True)])
    lines = dsr.release_stale(local_runner=local.answer)
    assert lines == []
    assert [m for (m, _o, _t) in local.commands] == ["probe"]


def test_fix_releases_each_stale_owner_with_its_own_call():
    local = FakeLocalLedger(rows=[_local_row("aa11", "host:192.0.2.10",
                                             _dead_local_pid(), False),
                                  _local_row("bb22", "host:192.0.2.11",
                                             _dead_local_pid(), False)])
    dsr.release_stale(local_runner=local.answer)
    assert [(m, o) for (m, o, _t) in local.commands] == [
        ("probe", ""), ("reconcile", "aa11"), ("reconcile", "bb22")]


def test_a_locally_live_owner_is_never_even_nominated_for_release():
    """The cheaper guarantee, upstream of the race: an owner this machine
    reports alive is never passed to reconcile at all."""
    local = FakeLocalLedger(rows=[_local_row(
        "beef", "host:192.0.2.10", os.getpid(), alive=True)])
    lines = dsr.release_stale(local_runner=local.answer)
    assert [m for (m, _o, _t) in local.commands] == ["probe"]
    assert lines == []
    assert [r["owner"] for r in local.rows] == ["beef"]


# ── the fence ──────────────────────────────────────────────────────────────

def test_production_local_runner_refuses_inside_pytest():
    """The most dangerous door is the one nearest home: without the fence an
    unforsaken suite would probe — and on --fix, could reach — the OPERATOR'S
    OWN ledger."""
    run = dsr._default_local_runner()
    res = run(dsr.local_argv(dsr.PROBE_MODE), 5)
    assert res["ok"] is False
    assert "refused" in res["stderr"]


def test_check_without_injection_cannot_read_a_real_ledger():
    res = dsr.check()  # no local_runner: the fence must hold
    assert res["ok"] is False
    assert "UNVERIFIABLE" in res["detail"]


def test_release_without_injection_cannot_release_locally():
    """The fence has teeth on the mutating half too: production under
    pytest is a REFUSED runner, so --fix reports NOT touched and never builds
    a reconcile argv against the operator's ledger."""
    lines = dsr.release_stale()
    assert any("NOT touched" in ln and "refused" in ln for ln in lines)


def test_production_local_runner_execs_under_sparkruns_own_python_only(
        monkeypatch):
    """What production DOES spawn, pinned: argv[0] is the RESOLVED sparkrun
    venv interpreter — never a PATH ``python3``, never ``shell=True`` —
    followed by the shared payload, and the timeout is forwarded."""
    monkeypatch.setattr(dsr.doctor_rows, "under_pytest", lambda: False)
    seen = {}

    def fake_spawn(argv, **kwargs):
        seen["argv"] = list(argv)
        seen["kwargs"] = kwargs
        return subprocess.CompletedProcess(
            argv, 0, json.dumps({"mode": "probe", "reservations": []}), "")

    monkeypatch.setattr(dsr.subprocess, "run", fake_spawn)
    run = dsr._default_local_runner(resolve_local=lambda: FIXTURE_SPARKRUN_PY)
    res = run(dsr.local_argv(dsr.PROBE_MODE), 7)

    assert res["ok"] is True
    assert seen["argv"][0] == FIXTURE_SPARKRUN_PY
    assert seen["argv"][1:] == dsr.local_argv(dsr.PROBE_MODE)
    assert "shell" not in seen["kwargs"] or seen["kwargs"]["shell"] is False
    assert seen["kwargs"]["timeout"] == 7


def test_unresolvable_local_venv_never_spawns_a_default_interpreter(
        monkeypatch):
    """The failure this pins is the v1.15.0 class in a new costume: a probe
    that cannot find its interpreter falls back to SOME python, gets an
    empty answer, and reports a clean ledger. Here the answer is an error
    and NOTHING is spawned."""
    monkeypatch.setattr(dsr.doctor_rows, "under_pytest", lambda: False)

    def no_spawn(*_a, **_k):
        raise AssertionError("a subprocess must not spawn when the venv is "
                             "unresolvable")

    monkeypatch.setattr(dsr.subprocess, "run", no_spawn)
    run = dsr._default_local_runner(resolve_local=lambda: None)
    res = run(dsr.local_argv(dsr.PROBE_MODE), 5)
    assert res["ok"] is False
    assert "unresolvable" in res["stderr"]
    assert dsr.check_local(run=run)["verdict"] == dsr.V_ERROR


def test_probe_never_names_a_ledger_path_or_a_connection():
    """Boundary pin, unchanged by RT-4: no sqlite import, no ``connect()``
    call, anywhere in the module — checked structurally, so a reworded
    comment cannot hide a new path."""
    imports, calls = set(), []
    for node in ast.walk(ast.parse(
            open(dsr.__file__, encoding="utf-8").read())):
        if isinstance(node, ast.Import):
            imports |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imports.add(node.module or "")
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Attribute):
                calls.append(fn.attr)
    assert "sqlite3" not in imports
    assert "connect" not in calls


# ── run_doctor wiring ──────────────────────────────────────────────────────

FAKE_CLUSTER = json.dumps([{"name": "hscc", "hosts": ["192.0.2.10"]}])


def _fleet_stubs():
    return {"_cluster_default_runner": lambda: '{"hosts": ["192.0.2.10"]}',
            "_status_runner": lambda cl: "",
            "_serving_raw": json.dumps({"units": []}),
            "_venv_python": "/home/hscc-fixture/.venvs/sparkrun/bin/python",
            "_lan_probe": lambda i, n: None}


def _patch_transport(monkeypatch, local=None):
    """Production default in run_doctor's wiring = the caller's fake ledger
    (default: an empty one). There is only one door to patch now."""
    monkeypatch.setattr(
        dsr, "_default_local_runner", lambda resolve_local=None: (
            local if local is not None else _clean_local()))


def _base_env(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    (home / "hermes-agent").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HSCC_DIR", str(tmp_path / ".hscc"))
    monkeypatch.setattr(doctor, "_sparkrun_ok",
                        lambda: doctor.Check("sparkrun", True, detail="stub"))
    return home


def test_run_doctor_renders_the_row_once(tmp_path, monkeypatch):
    dead = _dead_local_pid()
    local = FakeLocalLedger(rows=[_local_row("de11", "host:192.0.2.10",
                                             dead, False)])
    _patch_transport(monkeypatch, local=local.answer)
    home = _base_env(tmp_path, monkeypatch)
    res = doctor.run_doctor(
        str(home), _cluster_runner=lambda: FAKE_CLUSTER, fleet_checks=True,
        _ssh_factory=lambda h: (lambda c, t: {"ok": False, "stdout": "",
                                              "code": 127, "stderr": "stub"}),
        hscc_dir="/nonexistent", **_fleet_stubs())
    names = [c["name"] for c in res["checks"]]
    assert names.count(dsr.CHECK_NAME) == 1
    row = next(c for c in res["checks"] if c["name"] == dsr.CHECK_NAME)
    assert row["ok"] is False and row["fatal"] is False
    assert "4242" not in row["detail"]  # fixture sanity: the real pid, not a stub
    assert str(dead) in row["detail"] and "192.0.2.10" in row["detail"]
    # a stale reservation is a WARN: the preflight verdict does not sink
    assert dsr.CHECK_NAME not in res["fatal_failures"]


def test_run_doctor_row_answers_without_any_cluster_seams(tmp_path,
                                                          monkeypatch):
    """RT-4's rendering claim: the reservations row no longer needs a node
    transport at all. Give it only its own ledger — no _ssh_factory, no
    node stubs — and it still renders NAMED for a dead owner."""
    dead = _dead_local_pid()
    local = FakeLocalLedger(rows=[_local_row("a5f70df0", "host:192.0.2.10",
                                             dead, alive=False)])
    _patch_transport(monkeypatch, local=local.answer)
    home = _base_env(tmp_path, monkeypatch)
    # RT-10 second face of the same missing-stub class: the GPU-clock-cap
    # row resolves node hosts through the proven module seam
    # doctor._run_cluster_list, which this case left live (-> `sparkrun
    # cluster list --json` at the host's real CLI). Pin it like test_doctor
    # does; empty is a legitimate answer for this row.
    monkeypatch.setattr(doctor, "_run_cluster_list", lambda: "[]")
    res = doctor.run_doctor(
        str(home), _cluster_runner=lambda: "[]", fleet_checks=True,
        hscc_dir="/nonexistent",
        _cluster_default_runner=lambda: "[]",
        # RT-10 (t_d3567f87): this seam was silently UNSTUBBED — the case
        # reached `sparkrun status --cluster hscc --json` at the host's real
        # CLI (on main it exec'd and the row tolerated the answer; the
        # spawn guard now makes the missing stub loud). Sibling cases stub
        # it to ""/a payload; match that.
        _status_runner=lambda cl: "",
        _serving_raw=json.dumps({"units": []}),
        _venv_python="/home/hscc-fixture/.venvs/sparkrun/bin/python",
        _lan_probe=lambda i, n: None)
    row = next(c for c in res["checks"] if c["name"] == dsr.CHECK_NAME)
    assert row["ok"] is False and row["fatal"] is False
    assert "a5f70df0" in row["detail"] and str(dead) in row["detail"]
    assert dsr.LOCAL_TARGET in row["detail"]


def test_run_doctor_fleet_off_reports_skipped(tmp_path, monkeypatch):
    home = _base_env(tmp_path, monkeypatch)
    res = doctor.run_doctor(str(home), _cluster_runner=lambda: FAKE_CLUSTER,
                            fleet_checks=False)
    row = next(c for c in res["checks"] if c["name"] == dsr.CHECK_NAME)
    assert row["ok"] is True and "skipped" in row["detail"]


def test_fix_dispatch_releases_a_local_stale_owner(tmp_path):
    """``--fix`` is the ONLY path that releases, and its one seam is the
    local ledger: run_doctor_fix forwards it to release_stale and the
    reconcile argv actually goes."""
    dead = _dead_local_pid()
    local = FakeLocalLedger(rows=[_local_row("a5f70df0", "host:192.0.2.10",
                                             dead, alive=False)])
    home = tmp_path / "home"
    home.mkdir()
    (home / "hermes-agent").mkdir()
    config = home / "config.yaml"
    config.write_text("plugins:\n  enabled: [test]\n")
    res = doctor.run_doctor_fix(
        config_path=str(config), hermes_home=str(home),
        _cluster_runner=lambda: FAKE_CLUSTER,
        local_runner=local.answer)
    assert [(m, o) for (m, o, _t) in local.commands] == [("probe", ""),
                                                         ("reconcile",
                                                          "a5f70df0")]
    assert any("released owner a5f70df0" in ln for ln in res["fixes_applied"])


def test_fix_dispatch_never_releases_on_an_unanswered_probe(tmp_path):
    """The dispatch level, unfaked: production under pytest is a REFUSED
    local runner, so --fix says NOT touched and issues no reconcile — the
    fail-closed sentence this row has always had, now about the one ledger."""
    home = tmp_path / "home"
    home.mkdir()
    (home / "hermes-agent").mkdir()
    config = home / "config.yaml"
    config.write_text("plugins:\n  enabled: [test]\n")
    res = doctor.run_doctor_fix(
        config_path=str(config), hermes_home=str(home),
        _cluster_runner=lambda: FAKE_CLUSTER)
    assert any("NOT touched" in ln for ln in res["fixes_applied"])
