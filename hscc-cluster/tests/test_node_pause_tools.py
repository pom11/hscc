"""Tests for the node-pause agent tools (card t_c28f4f14).

The tools delegate to ``hscc_daemon.hscc``'s own verb functions, so these
tests are mostly about the DELEGATION contract: the dry-run default survives
the trip through the tool surface, ``confirm`` is the agent's spelling of
``--yes`` (the CLI's confirmation question, which replaced ``--apply`` on
11-22), the refusal reaches the agent as ``refused`` (not as a silent
empty result), and there is no argument combination by which a tool call
mutates something the CLI would refuse.

Hermetic: 192.0.2.x placeholders, and ``serving.load_serving`` /
``node_pause_exec.fetch_cluster_status`` / ``util.run_cmd`` all patched — no
subprocess, no fleet. Unlike the ``hscc_daemon`` suite, THIS suite has no
autouse ``~/.hscc`` isolation (it lives in another package), so the fixture
below seals the overlay and the heal ledger itself: without it, a passing
"pause a node" test would write a real pause into the operator's
``~/.hscc/node_pauses.json`` and the daemon would start skipping a live node.
"""

import ast
import json
import os
import re
from pathlib import Path

import pytest

import node_pause_tools as npt
from hscc_daemon import heal_breaker, node_pause_exec as npe
from hscc_daemon import node_pauses, serving, util

ORCH = "192.0.2.11"
W1 = "192.0.2.12"
W2 = "192.0.2.13"
# W3 runs TWO single-node models side by side: the operator's 11-22 rule allows
# this and stops both together, so the tool's allowed path needs a host that is
# not one-unit-per-node. W4 is the plain one-model case.
W3 = "192.0.2.14"
W4 = "192.0.2.15"

SERVING = {
    "port": 8000,
    "units": [
        {"id": "orch", "role": "orchestrator", "nodes": [ORCH], "port": 8000,
         "recipe": "/srv/recipes/orchestrator.yaml",
         "model": "meta-llm/Orch-8B", "tp": 1},
        {"id": "w1", "role": "worker", "nodes": [W1], "port": 8100,
         "recipe": "/srv/recipes/worker.yaml",
         "model": "meta-llm/Work-8B", "tp": 1},
        {"id": "wspan", "role": "worker", "nodes": [W1, W2], "port": 8200,
         "recipe": "/srv/recipes/worker-tp.yaml",
         "model": "meta-llm/Work-8B", "tp": 2},
        {"id": "w3a", "role": "worker", "nodes": [W3], "port": 8300,
         "recipe": "/srv/recipes/worker.yaml",
         "model": "meta-llm/Work-8B", "tp": 1},
        {"id": "w3b", "role": "worker", "nodes": [W3], "port": 8310,
         "recipe": "/srv/recipes/worker.yaml",
         "model": "meta-llm/Work-9B", "tp": 1},
        {"id": "w4", "role": "worker", "nodes": [W4], "port": 8400,
         "recipe": "/srv/recipes/worker.yaml",
         "model": "meta-llm/Work-7B", "tp": 1},
    ],
}


def _group(cid, recipe, hosts, port, model="meta-llm/Work-8B", served=None,
           tp=None):
    meta = {"recipe": recipe, "hosts": list(hosts), "port": port,
            "model": model}
    if served:
        meta["served_model_name"] = served
    if tp:
        meta["tensor_parallel"] = tp
    return {cid: {"meta": meta,
                  "containers": [{"host": h, "role": "worker",
                                  "status": "running", "image": "img"}
                                 for h in hosts]}}


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, cmd, timeout=None, **kw):
        self.calls.append([str(c) for c in cmd])
        return {"ok": True, "output": "", "stderr": ""}


def is_route_sync(cmd):
    """Whether one recorded argv is the proxy route sync of t_094756ba: a
    confirmed pause and a clean resume each add exactly ONE ``proxy sync``
    command, so lifecycle counts read off the non-sync commands and the
    sync is asserted for PRESENCE — the call itself is the fix."""
    return list(cmd)[1:3] == ["proxy", "sync"]


@pytest.fixture(autouse=True)
def _seal_hscc_state(tmp_path, monkeypatch):
    """This suite has no ~/.hscc isolation of its own — seal what these tools
    write before any test can reach the operator's real files."""
    monkeypatch.setattr(node_pauses, "HSCC_DIR", str(tmp_path / "hscc"))
    monkeypatch.setattr(heal_breaker, "HEAL_BREAKER_FILE",
                        str(tmp_path / "hscc" / "heal-breaker.json"))
    return tmp_path


@pytest.fixture(autouse=True)
def _seal_applied_state(tmp_path, monkeypatch):
    """Point the sanctioned applied-template reader at a per-test file.

    The guard consults ``~/.hscc/applied_template.json`` to name the declared
    orchestrator node, and unlike ``hscc_daemon/tests``, THIS suite has no
    ``~/.hscc`` isolation of its own. Sealed here (same doctrine as
    ``_seal_hscc_state`` above) so no test can be decided by — or read — the
    operator's live record. The reader itself is NOT stubbed: tests write a real
    record at this path and let ``declaration_agreement.load_applied_state`` read
    it, which is what keeps the guard honest about the reader it must use.
    """
    from hscc_daemon import declaration_agreement as da
    path = tmp_path / "hscc" / "applied_template.json"
    monkeypatch.setattr(da, "_APPLIED_STATE_REL", str(path))
    return path


@pytest.fixture
def fleet(monkeypatch):
    rec = Recorder()
    monkeypatch.setattr(serving, "load_serving", lambda path=None: SERVING)
    monkeypatch.setattr(npe, "fetch_cluster_status", lambda: ({
        "groups": {
            **_group("cid_orch", "/srv/recipes/orchestrator.yaml", [ORCH],
                     8000, model="meta-llm/Orch-8B",
                     served="meta-llm/Orch-8B orchestrator-model"),
            **_group("cid_w1", "/srv/recipes/worker.yaml", [W1], 8100,
                     served="meta-llm/Work-8B worker-model"),
            **_group("cid_span", "/srv/recipes/worker-tp.yaml", [W1, W2],
                     8200, tp=2, served="meta-llm/Work-8B worker-model"),
            **_group("cid_w3a", "/srv/recipes/worker.yaml", [W3], 8300,
                     served="meta-llm/Work-8B worker-model"),
            **_group("cid_w3b", "/srv/recipes/worker.yaml", [W3], 8310,
                     model="meta-llm/Work-9B",
                     served="meta-llm/Work-9B worker-model"),
            **_group("cid_w4", "/srv/recipes/worker.yaml", [W4], 8400,
                     model="meta-llm/Work-7B",
                     served="meta-llm/Work-7B worker-model"),
        },
        "solo_entries": [], "errors": {}, "idle_hosts": [],
        "preparing_hosts": [], "pending_ops": [], "total_containers": 0,
        "host_count": 0,
    }, None))
    monkeypatch.setattr(util, "run_cmd", rec)
    return rec


# ── the dry-run default survives the tool surface ──────────────────────────
class TestDryRunDefault:
    def test_pause_without_confirm_previews_and_changes_nothing(self, fleet):
        out = npt.node_pause({"host": W3})
        assert out["executed"] is False
        assert out["preview"] is True
        assert fleet.calls == [], "a preview must not stop anything"
        assert node_pauses.paused(W3) is None
        assert "confirm=true" in out["note"]
        # The plan itself is what the operator would have seen — both colocated
        # models listed, because the whole node goes down in one call.
        assert "w3a" in out["report"] and "w3b" in out["report"]
        assert W3 in out["report"]

    def test_resume_without_confirm_previews_and_changes_nothing(self, fleet):
        node_pauses.pause(W1, units=["w1", "wspan"], span_nodes=[W1, W2])
        out = npt.node_resume({"host": W1})
        assert out["executed"] is False and out["preview"] is True
        assert fleet.calls == []
        assert node_pauses.paused(W1) is not None
        assert "WOULD RESUME" in out["report"]

    def test_confirm_is_the_agents_spelling_of_yes(self, fleet):
        """`confirm: true` → `--yes`, and the answer is the SAME answer the CLI
        gives a typed y: everything on the node stops in one call.

        W3 carries two single-node models on purpose (operator 11-22: colocated
        solos are fine and ALL get paused), so this also proves the tool is not
        quietly one-unit-only.
        """
        out = npt.node_pause({"host": W3, "confirm": True})
        assert out["executed"] is True and out["ok"] is True
        stops = [c for c in fleet.calls if not is_route_sync(c)]
        assert len(stops) == 2 and all("stop" in " ".join(c) for c in stops), \
            fleet.calls
        assert sum(is_route_sync(c) for c in fleet.calls) == 1, \
            "the pause must re-sync the proxy route table exactly once " \
            "(t_094756ba)"
        entry = node_pauses.paused(W3)
        assert entry is not None and entry["stopped"] is True
        assert entry["units"] == ["w3a", "w3b"]
        assert out["stopped"] == ["w3a", "w3b"], (
            "the result must say what came down, not just that something did")

    def test_a_refusal_never_reports_a_stopped_list(self, fleet):
        """`stopped` is a claim about the fleet. A refused or previewed call has
        stopped nothing, so it must not carry the key at all."""
        for args in ({"host": W3}, {"host": W1, "confirm": True}):
            out = npt.node_pause(args)
            assert "stopped" not in out, out
            assert fleet.calls == []

    def test_the_stopped_list_comes_from_the_record_not_the_prose(self):
        """Structural pin for the line above: the list is read back through the
        CLI's own read-only verb, so it cannot be re-derived from a sentence (or
        from the overlay module directly — one door, see the delegation test)."""
        import inspect
        src = inspect.getsource(npt._recorded)
        assert "_node_paused" in src, (
            "_recorded stopped asking the CLI, so it is reading state by "
            "hand again — through the overlay module or by parsing prose")


class TestNoAgentEscapeHatch:
    """Every CLI refusal must arrive as a refusal here too."""

    def test_orchestrator_node_is_refused_without_force(self, fleet):
        out = npt.node_pause({"host": ORCH, "confirm": True})
        assert out["refused"] is True
        assert out["executed"] is False and out["ok"] is False
        assert "orchestrator model" in out["report"]
        assert fleet.calls == []
        assert node_pauses.paused(ORCH) is None

    def test_force_overrides_exactly_as_it_does_on_the_cli(self, fleet):
        out = npt.node_pause({"host": ORCH, "confirm": True, "force": True})
        assert out["executed"] is True
        assert node_pauses.paused(ORCH) is not None

    def test_a_multi_node_model_is_refused_and_no_argument_unlocks_it(self,
                                                                      fleet):
        """The old `span: true` door is GONE: W1 hosts one model that spans W2,
        so the pause is refused outright — confirm included, and whatever the
        agent calls.

        Rewritten from `test_span_unit_needs_span_even_with_confirm` (the #561/
        #567 opt-in, dropped by the operator on 11-22). The old test proved the
        opt-in was REQUIRED; this proves the opt-in does not EXIST.
        """
        out = npt.node_pause({"host": W1, "confirm": True})
        assert out["refused"] is True and out["executed"] is False
        assert "wspan" in out["report"], "the refusal names the blocking model"
        assert W2 in out["report"], "and the peer node it shares it with"
        assert fleet.calls == []
        assert node_pauses.paused(W1) is None

    def test_span_is_not_an_argument_anymore_on_either_surface(self, fleet):
        """No `--span` in the schema, and passing it is inert: it must not turn a
        refusal into a stop. The flag is gone from the CLI too (help audit), so
        a schema that still advertised it would promise a door the parser
        rejects."""
        for schema in (npt.NODE_PAUSE_SCHEMA, npt.NODE_RESUME_SCHEMA):
            assert "span" not in schema["properties"], schema["properties"]
        # Inert AND refused: the extra key changes nothing about the verdict.
        # (`fleet` is not decoration: without the patched status read this call
        # sweeps the real fleet for a verdict it never uses.)
        out = npt.node_pause({"host": W1, "span": True, "confirm": True})
        assert out["refused"] is True and out["executed"] is False

    def test_bad_until_is_refused_rather_than_parking_forever(self, fleet):
        out = npt.node_pause({"host": W3, "confirm": True, "until": "2days"})
        assert out["ok"] is False and out["executed"] is False
        assert "not a duration" in out["report"]
        assert node_pauses.paused(W3) is None


class TestResumeTool:
    def test_confirmed_resume_clears_pause_and_strikes(self, fleet):
        # The strikes are earned BEFORE the pause: #568 made note_heal a no-op
        # on a node the overlay holds, so a paused node accrues nothing and a
        # post-pause slate could never trip the breaker. The point of this test
        # is that a slate earned while healing SURVIVES the pause (which #568
        # documents: "strikes earned before the pause still count after the
        # resume") and that a confirmed resume clears it.
        for _ in range(7):
            heal_breaker.note_heal(W1)
        assert heal_breaker.strike_count(W1) == 7, (
            "the slate must be EARNED before the pause — without this pin "
            "the test cannot show the strikes the resume clears were "
            "actually accrued pre-pause")
        assert heal_breaker.suspended(W1) > 0.0
        node_pauses.pause(W1, units=["w1", "wspan"], span_nodes=[W1, W2])
        # The pause must still be in force at the moment of the resume, or this
        # silently degrades into a plain "resume an unparked node" case and
        # proves nothing about clearing strikes through a pause.
        assert node_pauses.paused(W1) is not None
        out = npt.node_resume({"host": W1, "confirm": True})
        assert out["executed"] is True and out["ok"] is True
        restarts = [c for c in fleet.calls if not is_route_sync(c)]
        assert restarts and all("--ensure" in " ".join(c) for c in restarts), \
            fleet.calls
        assert sum(is_route_sync(c) for c in fleet.calls) == 1, \
            "the resume must re-sync the proxy route table exactly once " \
            "(t_094756ba)"
        assert node_pauses.paused(W1) is None
        assert heal_breaker.strike_count(W1) == 0

    def test_span_sibling_is_pointed_at_the_owner(self, fleet):
        node_pauses.pause(W1, units=["w1", "wspan"], span_nodes=[W1, W2])
        out = npt.node_resume({"host": W2, "confirm": True})
        assert out["ok"] is False
        assert W1 in out["report"]
        assert fleet.calls == []


class TestPausedTool:
    def test_returns_the_overlay_as_structured_data(self, fleet):
        assert npt.node_paused({}) == {"ok": True, "rc": 0, "count": 0,
                                       "pauses": []}
        node_pauses.pause(W1, reason="disk swap", units=["w1"],
                          span_nodes=[W1, W2], stopped=True)
        out = npt.node_paused({})
        assert out["count"] == 1
        row = out["pauses"][0]
        assert row["host"] == W1
        assert row["reason"] == "disk swap"
        assert row["units"] == ["w1"]
        assert row["span_nodes"] == [W1, W2]

    def test_is_read_only(self, fleet):
        npt.node_paused({})
        assert fleet.calls == []


class TestDelegationIsTheWholeDesign:
    """The tools add no policy of their own — assert it structurally, so a
    future edit that re-implements a guard here is caught, not admired."""

    def test_report_is_the_cli_itsown_bytes(self, fleet):
        from hscc_daemon import hscc as unified
        import io
        from contextlib import redirect_stdout
        tool_args = {"host": W3}
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = unified._node_pause(cli_argv_for(tool_args))
        out = npt.node_pause(tool_args)
        assert out["report"] == buf.getvalue().strip()
        assert out["rc"] == rc

    def test_the_module_holds_no_executor_call_of_its_own(self):
        """No second path to the fleet: this module must not import or call
        the executor / node_pauses — everything goes through the CLI."""
        import inspect
        src = inspect.getsource(npt)
        for forbidden in ("node_pause_exec", "node_pauses.", "run_cmd",
                          "stop_units", "resume_units", "sparkrun"):
            assert forbidden not in src, (
                f"{forbidden} in node_pause_tools.py means a second "
                f"implementation of a policy the CLI already owns")

    def test_schemas_default_confirm_false_and_forbid_extra_keys(self):
        for schema in (npt.NODE_PAUSE_SCHEMA, npt.NODE_RESUME_SCHEMA):
            assert schema["properties"]["confirm"]["default"] is False
            assert schema["additionalProperties"] is False
            assert schema["required"] == ["host"]
        assert npt.NODE_PAUSED_SCHEMA["additionalProperties"] is False

    def test_manifest_declares_the_three_tools(self):
        """plugin.yaml is what `hermes tools` advertises. The drift test
        enforces full two-way equality with the registry; this pins that these
        three specifically are declared (a missing row there means the fleet
        never learns the tool exists, and verify.check_plugins cannot see it
        either)."""
        import re
        path = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "plugin.yaml")
        with open(path) as f:
            text = f.read()
        for name in ("node_pause", "node_resume", "node_paused"):
            assert re.search(rf"^\s+- {name}$", text, re.MULTILINE), name


# ── the guard, seen from both entry points (card t_51a11d16) ────────────────
# The uniform pool that made every node look like the orchestrator node. The
# verdict is decided ONCE, in node_pause_exec; the CLI verb prints it and this
# tool delegates to the verb — so these two agree by construction. Construction
# is exactly what a refactor breaks, so it is asserted per outcome here, in the
# one suite where both entry points are importable.
POOL_A, POOL_B, POOL_C, POOL_D = ("192.0.2.21", "192.0.2.22", "192.0.2.23",
                                  "192.0.2.24")
POOL_NODES = (POOL_A, POOL_B, POOL_C, POOL_D)
POOL_PORTS = tuple(8000 + i for i in range(len(POOL_NODES)))
POOL_RECIPE = "/srv/recipes/pool.yaml"
POOL_MODEL = "meta-llm/Pool-8B"
POOL_SERVED = f"{POOL_MODEL} worker-model orchestrator-model"

POOL_SERVING = {
    "port": POOL_PORTS[0],
    "uniform_pool": True,
    "units": [{"id": f"pool-{i}",
               "role": "orchestrator" if i == 0 else "worker",
               "nodes": [h], "port": p, "recipe": POOL_RECIPE,
               "model": POOL_MODEL, "tp": 1}
              for i, (h, p) in enumerate(zip(POOL_NODES, POOL_PORTS))],
}


def pool_status(down=()):
    groups = {}
    for i, (h, p) in enumerate(zip(POOL_NODES, POOL_PORTS)):
        if h in down:
            continue
        groups.update(_group(f"cid_pool_{i}", POOL_RECIPE, [h], p,
                             model=POOL_MODEL, served=POOL_SERVED))
    return {"groups": groups, "solo_entries": [], "errors": {},
            "idle_hosts": [], "preparing_hosts": [], "pending_ops": [],
            "total_containers": 0, "host_count": 0}


def pool_declare(path, node):
    """A real applied-template record for the sanctioned reader to find."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "template": "4node-flash-next-all", "uniform_pool": True,
        "orchestrator_node": node, "units": len(POOL_NODES)}))


@pytest.fixture
def pool(monkeypatch, _seal_applied_state):
    """Uniform pool + a record naming POOL_A the declared orchestrator node."""
    rec = Recorder()
    monkeypatch.setattr(serving, "load_serving", lambda path=None: POOL_SERVING)
    monkeypatch.setattr(npe, "fetch_cluster_status",
                        lambda: (pool_status(), None))
    monkeypatch.setattr(util, "run_cmd", rec)
    pool_declare(_seal_applied_state, POOL_A)
    return rec


def cli_pause(argv_tail):
    """Drive the verb directly — the same function the tool delegates to.

    ``argv_tail`` is what remains after ``node pause``, exactly what
    :func:`node_pause_tools.node_pause` builds and hands over.
    """
    from hscc_daemon import hscc as unified
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    rc = None
    try:
        with redirect_stdout(buf):
            rc = unified._node_pause(list(argv_tail))
    except SystemExit as e:  # a verb must RETURN, never exit
        rc = e.code if isinstance(e.code, int) else 0
    return rc, buf.getvalue().strip()


def cli_argv_for(tool_args):
    """The CLI argv the tool builds for these args, derived — not hand-written.

    The tool's no-confirm door IS `--dry-run` and its confirm door IS `--yes`.
    Writing the two spellings out side by side in every test is how this file
    stayed green while the two doors had already diverged (the `--apply` era
    compared a bare CLI argv against a tool call that sent a flag), so the CLI
    side is computed from the tool's own mapping here.
    """
    argv = [tool_args["host"]]
    if tool_args.get("reason"):
        argv += ["--reason", str(tool_args["reason"])]
    if tool_args.get("until"):
        argv += ["--until", str(tool_args["until"])]
    if tool_args.get("force"):
        argv.append("--force")
    argv.append("--yes" if tool_args.get("confirm") else "--dry-run")
    return argv


class TestBothEntryPointsSayTheSameThing:
    """One guard, two doors: identical verdict AND identical bytes on every case.

    A refusal that arrives here as an empty preview — or a note the agent never
    sees because only the CLI prints it — is the failure mode this pins.
    """

    #: (tool args, must the pause be refused?)
    CASES = [
        ({"host": POOL_B}, False),                                 # replica
        ({"host": POOL_A}, True),                                  # declared
        ({"host": POOL_D}, False),                                 # replica
    ]

    @pytest.mark.parametrize("tool_args,refused", CASES)
    def test_verdict_and_report_are_identical(self, pool, tool_args, refused):
        rc, text = cli_pause(cli_argv_for(tool_args))
        out = npt.node_pause(dict(tool_args))
        assert out["report"] == text, "the agent must see the operator's report"
        assert out["rc"] == rc
        assert out["refused"] is refused
        assert ("REFUSED" in text) is refused
        assert out["executed"] is False, "dry run through both doors"
        assert pool.calls == []

    def test_a_replica_allows_and_the_note_reaches_the_agent(self, pool):
        out = npt.node_pause({"host": POOL_B})
        assert out["refused"] is False
        assert "orchestrator-model stays served by 3 other node(s)" \
            in out["report"], out["report"]

    def test_the_declared_node_refusal_reaches_the_agent(self, pool):
        out = npt.node_pause({"host": POOL_A, "confirm": True})
        assert out["refused"] is True and out["executed"] is False
        assert "declared orchestrator node" in out["report"], out["report"]
        assert pool.calls == []
        assert node_pauses.paused(POOL_A) is None

    def test_a_last_healthy_server_refuses_through_the_tool_too(self, pool,
                                                                monkeypatch):
        monkeypatch.setattr(
            npe, "fetch_cluster_status",
            lambda: (pool_status(down={POOL_A, POOL_C, POOL_D}), None))
        out = npt.node_pause({"host": POOL_B, "confirm": True})
        assert out["refused"] is True
        assert "would leave no healthy unit" in out["report"], out["report"]
        assert pool.calls == []

    def test_parked_replicas_do_not_count_as_servers_through_the_tool(self,
                                                                      pool):
        for h in (POOL_A, POOL_C, POOL_D):
            node_pauses.pause(h, units=[f"pool-{POOL_NODES.index(h)}"])
        out = npt.node_pause({"host": POOL_B})
        assert out["refused"] is True, out["report"]
        assert "paused and therefore not counted" in out["report"]

    def test_force_agrees_in_both_doors_and_overrides_either_ground(self, pool):
        """POOL_A is refused by the declaration, so --force must be announced;
        POOL_B needed no override, so --force must NOT invent an override note —
        both doors have to say the same thing in both cases.

        The byte comparison runs on PREVIEW pairs only. A confirmed pair is not
        comparable byte-for-byte by construction: the first door to run stops
        the node and writes the record, and the second door is then answering a
        different question ("this node is already parked"). Those pairs are
        compared on VERDICT here and driven separately, which is what the
        `--force` override claim actually needs.
        """
        for tool_args, expect in (
                ({"host": POOL_A, "force": True},
                 "note: --force given, but this host is the applied "
                 "template's declared orchestrator node."),
                ({"host": POOL_B, "force": True},
                 "note: orchestrator-model stays served by 3 other node(s)")):
            rc, text = cli_pause(cli_argv_for(tool_args))
            out = npt.node_pause(dict(tool_args))
            assert out["report"] == text and out["rc"] == rc
            assert out["refused"] is False and rc == 0, text
            assert expect in text, text
            assert out["executed"] is False, text
        assert pool.calls == [], "--force without confirm is still a preview"

        # The override is real on both surfaces, not just printed. Each door
        # gets a clean overlay: POOL_A is the host the declaration refuses, so
        # a `--force` that did not override would exit 1 and record nothing.
        for tool_args in ({"host": POOL_A, "force": True, "confirm": True},
                          {"host": POOL_B, "force": True, "confirm": True}):
            node_pauses.clear(tool_args["host"])
            rc, text = cli_pause(cli_argv_for(tool_args))
            assert rc == 0 and "REFUSED" not in text, text
            assert node_pauses.paused(tool_args["host"]) is not None
            node_pauses.clear(tool_args["host"])
            out = npt.node_pause(dict(tool_args))
            assert out["rc"] == 0 and out["refused"] is False, out["report"]
            assert out["executed"] is True, out["report"]
            assert node_pauses.paused(tool_args["host"]) is not None
        # 4 confirmed pauses: 4 stops plus 4 route re-syncs (t_094756ba).
        assert len([c for c in pool.calls if not is_route_sync(c)]) == 4, \
            pool.calls
        assert sum(is_route_sync(c) for c in pool.calls) == 4, \
            "every confirmed pause re-syncs the route table (t_094756ba)"

    def test_the_tool_decides_nothing_about_the_orchestrator_itself(self):
        """Structural pin: this handler delegates and reports. If a guard ever
        re-appears here, the agent is running a second orchestrator policy —
        the exact shape of the bug this card removed from the CLI."""
        import inspect
        body = ast.parse(inspect.getsource(npt.node_pause))
        touched = {n.attr for n in ast.walk(body) if isinstance(n,
                                                                ast.Attribute)}
        assert "_node_pause" in touched, (
            "the handler no longer delegates to the CLI verb, so it is deciding "
            "something for itself again")
        banned = {"orchestrator_pause_guard", "orchestrator_flag",
                  "orchestrator_alias_units", "plan", "paused_nodes",
                  "load_applied_state", "orchestrator_nodes", "serving_dict",
                  "stop_units", "resume_units"}
        assert not (touched & banned), (
            f"the tool touches policy directly: {sorted(touched & banned)}")
        said = [n.value for n in ast.walk(body)
                if isinstance(n, ast.Constant) and isinstance(n.value, str)]
        assert not [s for s in said if "orchestrator" in s.lower()], (
            "the refusal wording belongs to the guard, not to this surface")


# ── the fixture-ordering class that made these tests red ───────────────────
class TestNoStrikeAccrualBehindAPause:
    """Guard, not a behaviour test: no fixture in THIS file may expect heal
    strikes to accrue for a node its own setup has already parked.

    ``heal_breaker.note_heal()`` deliberately accrues NOTHING while the
    node-pause overlay covers the node — no strike, no ledger write, ``tripped``
    False (#568; its own docstring, pinned by
    ``test_heal_breaker_node_pause_t_e6ee7e60.py``). A fixture that seeds the
    pause BEFORE the strikes therefore builds no slate at all, and every later
    ``strike_count``/``suspended`` assertion reads a ledger nothing wrote — which
    is exactly how this file's resume test arrived red on main, twelve minutes
    behind the breaker change it was written against. Each leg carries its own
    copy of this guard because the legs are separate pytest processes and cannot
    import one another.

    It reads THIS file's own source, so the pin travels with the fixtures and
    needs no production seam, and it fires only where a test DEMANDS a non-empty
    slate (``strike_count(...) == n`` with n non-zero, ``["count"] == n``, or
    ``suspended(...) > x``). A test asserting the ABSENCE of accrual for a parked
    node is the contract rather than a violation, so ``strike_count(...) == 0``
    stays perfectly legal to write — that is what keeps this guard from ever
    eating the pin it is standing on.

    Matching is host-keyed, so a fixture may legitimately park one node and keep
    striking another. A pause seeded with no host argument matches any host
    rather than nothing.
    """

    # Leaf names: what parks a node, what earns a strike, what reads the slate.
    PARKING = ("pause", "seed_pause", "park", "node_pause")
    ACCRUING = "note_heal"
    READS = ("strike_count", "suspended")

    @staticmethod
    def _leaf(call):
        """``heal_breaker.note_heal`` / ``node_pauses.pause`` -> the last dotted
        name."""
        node, leaf = call.func, ""
        while isinstance(node, ast.Attribute):
            leaf, node = node.attr, node.value
        if not leaf and isinstance(node, ast.Name):
            leaf = node.id
        return leaf

    @classmethod
    def _host(cls, call, source):
        """Source text of the host a call parks or strikes: the first positional
        argument, else a ``host=`` keyword, else ``"*"``. A pause seeded with
        neither parks this file's default host, so it has to match any host
        rather than none."""
        if call.args:
            return ast.get_source_segment(source, call.args[0])
        for kw in call.keywords:
            if kw.arg == "host":
                return ast.get_source_segment(source, kw.value)
        return "*"

    @staticmethod
    def _same(a, b):
        """Same host? Compares NAME TOKENS, not substrings, so `W1` is never
        mistaken for a `W10`/`W12`, while a dict argument such as
        ``{"host": W1}`` still matches `W1`."""
        if "*" in (a, b):
            return True
        tokens = lambda text: {  # noqa: E731 - tiny local helper, used twice
            t for t in re.findall(r"\d+\.\d+\.\d+\.\d+|[A-Za-z_]\w*", text)}
        return bool(tokens(a) & tokens(b))

    @staticmethod
    def _demands(comparison):
        """True when the comparison REQUIRES a non-empty slate: ``> x``, ``!= n``,
        or ``== n`` with a truthy n. ``== 0`` is the suppression contract."""
        consts = [c.value for c in comparison.comparators
                  if isinstance(c, ast.Constant)
                  and isinstance(c.value, (int, float))]
        if not consts:
            return False
        if any(isinstance(op, (ast.Gt, ast.GtE)) for op in comparison.ops):
            return True
        if any(isinstance(op, (ast.Lt, ast.LtE)) for op in comparison.ops):
            return False
        return (any(isinstance(op, ast.NotEq) for op in comparison.ops)
                or any(consts))

    def _demanded_hosts(self, fn, source):
        """Hosts this test demands a non-empty slate for."""
        out = []
        for node in ast.walk(fn):
            if not isinstance(node, ast.Compare) or not self._demands(node):
                continue
            left = node.left
            if isinstance(left, ast.Call) and self._leaf(left) in self.READS:
                out.append(self._host(left, source))
            elif (isinstance(left, ast.Subscript)
                  and isinstance(left.slice, ast.Constant)
                  and left.slice.value == "count"
                  and isinstance(left.value, ast.Call)
                  and self._leaf(left.value) == self.ACCRUING):
                out.append(self._host(left.value, source))
        return out

    def test_no_fixture_accrues_strikes_behind_its_own_pause(self):
        source = Path(__file__).read_text(encoding="utf-8")
        bad = []
        for fn in (n for n in ast.walk(ast.parse(source))
                   if isinstance(n, ast.FunctionDef)
                   and n.name.startswith("test_")):
            calls = [c for c in ast.walk(fn) if isinstance(c, ast.Call)]
            parks = [(self._host(c, source), c.lineno) for c in calls
                     if self._leaf(c) in self.PARKING]
            heals = [(self._host(c, source), c.lineno) for c in calls
                     if self._leaf(c) == self.ACCRUING]
            if not parks or not heals:
                continue
            demanded = self._demanded_hosts(fn, source)
            for park_host, park_line in parks:
                for heal_host, heal_line in heals:
                    if heal_line <= park_line:
                        continue
                    if not self._same(park_host, heal_host):
                        continue
                    if any(self._same(h, heal_host) for h in demanded):
                        bad.append(
                            f"{fn.name}:{park_line} parks the node, then expects "
                            f"note_heal at line {heal_line} (host {heal_host}) to "
                            f"accrue — a parked node accrues nothing (#568); "
                            f"accrue the slate first, then park")
        assert bad == [], "\n".join(bad)
