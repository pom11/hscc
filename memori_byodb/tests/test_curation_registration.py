"""Curation-tool registration gate (t_75175f60, operator ruling 2026-11-23).

The mutating memori surface (list / forget / edit / compact) registers ONLY
for the bootstrap-named main orchestrator, by the SAME mechanism the cluster
catalog uses: ``main_orch.plugin_tools_allowed(ctx)``. Workers keep the
recall-side tools and gain nothing new.

Hermetic: every case resolves against a fixture ``HSCC_DIR`` state document
and a fixture HERMES_HOME tree under ``tmp_path`` — never the live
``~/.hscc`` or ``~/.hermes``. The curation schemas themselves are owned by
the curation-tools change; this suite filters a FIXTURE roster, so it is
green before and after that change lands.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

import memori_byodb as mb


CURATED = ["memori_byodb_list", "memori_byodb_forget",
           "memori_byodb_edit", "memori_byodb_compact"]
RECALL_SIDE = ["memori_byodb_recall", "memori_byodb_recall_summary",
               "memori_byodb_feedback"]


class _Ctx:
    """Stub PluginContext: a profile name, nothing else it must answer."""

    def __init__(self, profile_name):
        self.profile_name = profile_name


def _fixture_main(tmp_path, monkeypatch, name="general"):
    """Point HSCC_DIR at a tmp state doc storing ``name`` as the main."""
    hscc = tmp_path / "hscc"
    hscc.mkdir()
    (hscc / "main-orchestrator.json").write_text(
        json.dumps({"name": name}), encoding="utf-8")
    monkeypatch.setenv("HSCC_DIR", str(hscc))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes" / "profiles" / name))
    return name


def _resolver():
    mod = mb._load_main_orch()
    if mod is None:
        pytest.skip("hscc-roles/main_orch.py not importable in this leg "
                    "(no PyYAML); a resolver-less tree is itself a DENY, "
                    "pinned without a fixture by "
                    "test_gate_fails_closed_without_resolver — only the "
                    "main-POSITIVE paths need the resolver to load")
    return mod


# ── the filter ──────────────────────────────────────────────────────────────

def test_curation_names_are_the_four_delivered_tools():
    # Pins the constant against the tool names the curation tools ship as.
    assert set(mb.CURATION_TOOL_NAMES) == set(CURATED)


def test_filter_denied_cuts_curation_and_keeps_everything_else():
    roster = [{"name": n} for n in RECALL_SIDE + CURATED]
    kept = mb.curation_schemas(roster, allowed=False)
    assert [s["name"] for s in kept] == RECALL_SIDE


def test_filter_allowed_returns_the_full_roster_unchanged():
    roster = [{"name": n} for n in RECALL_SIDE + CURATED]
    kept = mb.curation_schemas(roster, allowed=True)
    assert kept == roster
    assert kept is not roster  # a copy: callers may not alias TOOL_SCHEMAS


# ── the provider surface ────────────────────────────────────────────────────

def _fixture_schemas():
    return [{"name": n} for n in RECALL_SIDE + CURATED]


def test_provider_denied_exposes_no_curation_tools(monkeypatch):
    monkeypatch.setattr(mb, "TOOL_SCHEMAS", _fixture_schemas())
    names = {s["name"] for s in
             mb.MemoriBYODBMProvider(curation_allowed=False).get_tool_schemas()}
    assert names == set(RECALL_SIDE)


def test_provider_allowed_exposes_the_full_roster(monkeypatch):
    monkeypatch.setattr(mb, "TOOL_SCHEMAS", _fixture_schemas())
    names = {s["name"] for s in
             mb.MemoriBYODBMProvider(curation_allowed=True).get_tool_schemas()}
    assert names == set(RECALL_SIDE) | set(CURATED)


def test_workers_keep_exactly_the_tools_they_have_today():
    """Against the LIVE roster (post-#934: it carries the curation entries),
    a denied worker loses exactly the four curation entries and keeps every
    recall-side schema the roster has — no other cut, no gain."""
    names = {s["name"] for s in
             mb.MemoriBYODBMProvider(curation_allowed=False).get_tool_schemas()}
    assert names == {s["name"] for s in mb.TOOL_SCHEMAS} - set(CURATED)


def test_provider_default_denies_curation_when_the_flag_is_not_passed(monkeypatch):
    """DEFAULT-DENY: constructing the provider WITHOUT curation_allowed is a
    deny. Mutating a shared db is never the zero-value default — the flag
    must be handed over explicitly, from the resolved gate, by register()."""
    monkeypatch.setattr(mb, "TOOL_SCHEMAS", _fixture_schemas())
    names = {s["name"] for s in mb.MemoriBYODBMProvider().get_tool_schemas()}
    assert names == set(RECALL_SIDE)
    assert names.isdisjoint(CURATED)


# ── the gate (one resolver, fixture state, two worker profiles minimum) ─────

def test_gate_allows_the_bootstrap_named_main(tmp_path, monkeypatch):
    _resolver()
    name = _fixture_main(tmp_path, monkeypatch, name="general")
    assert mb.main_orchestrator_may_curate(_Ctx(name)) is True


def test_gate_denies_named_worker_profiles(tmp_path, monkeypatch):
    _resolver()
    _fixture_main(tmp_path, monkeypatch, name="general")
    for worker in ("devops", "backend-engineer"):
        assert mb.main_orchestrator_may_curate(_Ctx(worker)) is False, worker


def test_gate_denies_project_orchestrator_and_root_home(tmp_path, monkeypatch):
    _resolver()
    _fixture_main(tmp_path, monkeypatch, name="general")
    # A *-orch is NOT the main: the cluster rule names ONE main by bootstrap.
    assert mb.main_orchestrator_may_curate(_Ctx("demo-orch")) is False
    # The root/gateway home keeps hooks and CLI verbs, not model tools.
    assert mb.main_orchestrator_may_curate(_Ctx("default")) is False


def test_gate_fails_closed_without_resolver(monkeypatch):
    # No resolver on the path → NOTHING is grantable, not even a name that
    # would resolve to <main>: an unresolvable identity is a deny, never a
    # grant (the fail-CLOSED reversal from the cluster gate's fail-open).
    monkeypatch.setattr(mb, "_load_main_orch", lambda: None)
    assert mb.main_orchestrator_may_curate(_Ctx("devops")) is False
    assert mb.main_orchestrator_may_curate(_Ctx("general")) is False


def test_gate_fails_closed_on_a_throwing_resolver(monkeypatch):
    class _Boom:
        def _ctx_profile_name(self, ctx):
            return getattr(ctx, "profile_name", None)

        def plugin_tools_allowed(self, ctx):
            raise RuntimeError("resolver down")

    monkeypatch.setattr(mb, "_load_main_orch", lambda: _Boom())
    assert mb.main_orchestrator_may_curate(_Ctx("devops")) is False


# ── register() wiring ───────────────────────────────────────────────────────

class _RegCtx:
    def __init__(self, profile_name):
        self.profile_name = profile_name
        self.provider: Any = None

    def register_memory_provider(self, provider):
        self.provider = provider


def test_register_threads_the_gate_into_the_provider(tmp_path, monkeypatch):
    _resolver()
    _fixture_main(tmp_path, monkeypatch, name="general")

    main_ctx = _RegCtx("general")
    mb.register(main_ctx)
    assert main_ctx.provider._curation_allowed is True

    worker_ctx = _RegCtx("devops")
    mb.register(worker_ctx)
    assert worker_ctx.provider._curation_allowed is False


def test_register_survives_a_raising_gate_and_denies_curation(monkeypatch):
    """resolver-raises: a gate that THROWS during register() denies curation
    and lets no exception escape — the provider still registers, and the
    recall-side tools still work, not merely expose."""
    monkeypatch.setattr(mb, "TOOL_SCHEMAS", _fixture_schemas())

    def _boom(ctx):
        raise RuntimeError("gate down")

    monkeypatch.setattr(mb, "main_orchestrator_may_curate", _boom)
    ctx = _RegCtx("devops")
    mb.register(ctx)  # must not raise

    names = {s["name"] for s in ctx.provider.get_tool_schemas()}
    assert names == set(RECALL_SIDE)

    class _Client:
        def agent_recall(self, params):
            return {"results": [params.get("query")]}

    ctx.provider._client = _Client()
    payload = json.loads(ctx.provider.handle_tool_call(
        "memori_byodb_recall", {"query": "q"}))
    assert payload["results"] == ["q"]


def test_non_main_and_missing_ctx_denied_while_main_still_exposes(
        tmp_path, monkeypatch):
    """Both directions of the fail-closed fix, end to end through register():
    a worker context and a ctx with NO usable profile_name register WITHOUT
    the curation tools, while the bootstrap-named main still gets the full
    roster — the fix must never be a blanket-off."""
    _resolver()
    name = _fixture_main(tmp_path, monkeypatch, name="general")
    monkeypatch.setattr(mb, "TOOL_SCHEMAS", _fixture_schemas())

    # Missing/unresolvable context: denied at the gate, BEFORE the resolver
    # wrapper's own unknown-ctx fail-open branch can answer.
    assert mb.main_orchestrator_may_curate(_Ctx(None)) is False
    assert mb.main_orchestrator_may_curate(_Ctx("")) is False

    worker_ctx = _RegCtx("devops")
    mb.register(worker_ctx)
    worker_names = {s["name"] for s in worker_ctx.provider.get_tool_schemas()}
    assert worker_names == set(RECALL_SIDE)

    main_ctx = _RegCtx(name)
    mb.register(main_ctx)
    main_names = {s["name"] for s in main_ctx.provider.get_tool_schemas()}
    assert main_names == set(RECALL_SIDE) | set(CURATED)
