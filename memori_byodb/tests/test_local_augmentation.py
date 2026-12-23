"""Regression tests for memori_byodb/local_augmentation.py.

Covers t_57e5b3f7: `process()` used to pass a list of plain dicts to the
SDK's ``_schedule_entity_writes`` (which expects a ``Memories`` object), so
every capture raised ``AttributeError: 'list' object has no attribute
'entity'`` before any conversation / message / fact row was written.

Covers t_25592174: an augmentation failure logged an EMPTY message (several
aiohttp connection errors have ``str() == ''``), and every failed turn was
dropped with no retry — a proxy outage stored nothing and re-attempted
nothing after recovery.

These tests are hermetic: the local LLM endpoint is stubbed (no network) and
the driver is a fake recording the calls the augmentation would make — so no
live or scratch SQLite DB is touched, and the SDK's ``memori`` package is NOT
imported (its name collides with the repo's cloud ``memori`` plugin when the
worktree root is on sys.path).
"""

from __future__ import annotations

import asyncio
import os
import sys
from typing import Any

import aiohttp
import pytest

import memori_byodb.local_augmentation as la
from memori_byodb.local_augmentation import LocalLLMAugmentation


def test_home_plugins_dir_is_not_on_sys_path():
    """t_25592174 test-gotcha (reviewer-measured): ``~/.hermes/plugins/google``
    is a REGULAR package (no ``__init__`` chain into submodules) and shadows
    ``google.protobuf`` the moment the deployed plugins dir lands on
    ``sys.path``. The suite imports the provider as ``memori_byodb.*``, which
    never needs (and must never get) the plugins dir itself."""
    home_plugins = os.path.expanduser("~/.hermes/plugins")
    leaked = [p for p in sys.path if p and os.path.abspath(p) == home_plugins]
    assert not leaked, (
        f"sys.path entry {home_plugins} shadows google.protobuf via the "
        "regular package ~/.hermes/plugins/google")


class _Msg:
    def __init__(self, role: str, content: str):
        self.role = role
        self.content = content


class _Payload:
    conversation_id: str
    entity_id: str
    process_id: str | None
    conversation_messages: list[_Msg]

    def __init__(self, *, conversation_id: str, entity_id: str,
                 process_id: str | None, conversation_messages: list[_Msg]):
        self.conversation_id = conversation_id
        self.entity_id = entity_id
        self.process_id = process_id
        self.conversation_messages = conversation_messages


class _Ctx:
    def __init__(self, payload: _Payload):
        self.payload = payload
        self.data: dict[str, Any] = {}


class _Driver:
    """Fake driver recording augmentation write calls."""

    def __init__(self) -> None:
        self.entity_creates: list[str] = []
        self.conversation_creates: list[tuple] = []
        self.message_creates: list[tuple] = []
        self.fact_creates: list[tuple] = []

        self.entity = _Entity(self)
        self.conversation = _Conversation(self)
        self.entity_fact = _EntityFact(self)


class _Entity:
    def __init__(self, outer: _Driver) -> None:
        self._outer = outer

    def create(self, external_id: str) -> int:
        self._outer.entity_creates.append(external_id)
        return 1


class _Conversation:
    def __init__(self, outer: _Driver) -> None:
        self._outer = outer
        self.message = _ConversationMessage(outer)

    def create(self, session_id: str, timeout: int) -> int:
        self._outer.conversation_creates.append((session_id, timeout))
        return 10


class _ConversationMessage:
    def __init__(self, outer: _Driver) -> None:
        self._outer = outer

    def create(self, conv_id, role, type_, content):
        self._outer.message_creates.append((conv_id, role, type_, content))


class _EntityFact:
    def __init__(self, outer: _Driver) -> None:
        self._outer = outer

    def create(self, entity_id, facts, embeddings, conversation_id):
        self._outer.fact_creates.append(
            (entity_id, facts, embeddings, conversation_id)
        )


def test_parse_response_parses_facts():
    aug = LocalLLMAugmentation()
    response = (
        '[{"subject": "user", "predicate": "prefers", "object": "tea", '
        '"confidence": 0.9}]'
    )
    parsed = aug._parse_response(response)
    assert len(parsed) == 1
    assert parsed[0]["content"] == "user prefers tea"
    assert parsed[0]["metadata"]["predicate"] == "prefers"
    assert parsed[0]["metadata"]["confidence"] == 0.9


def test_parse_response_strips_markdown_fence():
    aug = LocalLLMAugmentation()
    response = (
        "```json\n"
        '[{"subject": "project", "predicate": "uses", "object": "sqlite", '
        '"confidence": 1.0}]\n'
        "```"
    )
    parsed = aug._parse_response(response)
    assert len(parsed) == 1
    assert parsed[0]["content"] == "project uses sqlite"


def test_parse_response_skips_invalid_facts_and_stores_nothing_unparseable():
    aug = LocalLLMAugmentation()
    # One valid, one missing object -> only the valid survives.
    parsed = aug._parse_response(
        '[{"subject": "a", "predicate": "is", "object": "x", "confidence": 0.8},'
        '{"subject": "b", "predicate": "is", "object": "", "confidence": 0.8}]'
    )
    assert len(parsed) == 1
    assert parsed[0]["content"] == "a is x"

    # No fact list -> nothing stored (the old "Extraction: <reply>" fallback
    # filled memory with model reasoning).
    assert aug._parse_response("not json at all") == []
    assert aug._parse_response("We need answer user's request: extract facts...") == []


def test_parse_response_finds_the_list_after_reasoning_or_in_an_open_fence():
    aug = LocalLLMAugmentation()
    fact = '{"subject": "hscc", "predicate": "uses", "object": "kanban", "confidence": 0.9}'
    after_reasoning = f"We need to extract facts. Output:\n[{fact}]\nDone."
    assert [m["content"] for m in aug._parse_response(after_reasoning)] == ["hscc uses kanban"]
    open_fence = f"```json\n[{fact}]\n"
    assert [m["content"] for m in aug._parse_response(open_fence)] == ["hscc uses kanban"]
    bad_confidence = '[{"subject": "a", "predicate": "is", "object": "b", "confidence": "high"}]'
    assert aug._parse_response(bad_confidence)[0]["metadata"]["confidence"] == 0.8


def _run(coro):
    return asyncio.run(coro)


# ── Truncated fact lists (MT-1 write-loss salvage) ─────────────────────────
# Real shape from the gateway log, ~/.hermes/logs/errors.log 2026-12-20 19:04
# / 22:27 and 2026-12-21 09:27: the reply BEGINS as a valid JSON array and the
# recorded tail stops mid-token (the logger's own [:200] cut mirrors the
# max_tokens cut these replies died at). Node references scrubbed; shape kept.
REAL_TRUNCATED = (
    '[   {"subject": "user", "predicate": "role", "object": '
    '"reviewer/operator who reviews DRAFT PRs and triages findings", '
    '"confidence": 0.98},   {"subject": "user", "predicate": "prefers '
    'workflow", "obje'
)
# Same log source, 2026-12-20 22:27 — cut mid-KEY, so even the first object
# is incomplete and nothing may be salvaged.
REAL_TRUNCATED_HEAD_CUT = (
    '[   {"subject": "issue #546", "predicate": "original premise was", '
    '"object": "WRONG — it was not a \'commit-then-400\' from BC; the 400 '
    'was the app\'s own AL guard blocking a duplicate press", "confidenc'
)


def test_truncated_fixture_shape_is_what_the_salvage_faces():
    # The fixtures above must stay "valid prefix, unterminated tail": a
    # wholesale json.loads of either must fail, else the tests below prove
    # nothing about the salvage path.
    import json

    for fixture in (REAL_TRUNCATED, REAL_TRUNCATED_HEAD_CUT):
        try:
            json.loads(fixture)
        except json.JSONDecodeError:
            continue
        raise AssertionError(f"fixture unexpectedly parses whole: {fixture[:60]}")


def test_parse_response_salvages_complete_objects_from_real_truncated_reply():
    aug = LocalLLMAugmentation()
    parsed = aug._parse_response(REAL_TRUNCATED)
    # The one complete object is stored; the unterminated tail is dropped —
    # exactly the write-loss this card measured (18 discards over 12-20/21).
    assert len(parsed) == 1
    assert parsed[0]["content"] == (
        "user role reviewer/operator who reviews DRAFT PRs and triages findings"
    )
    assert parsed[0]["metadata"]["confidence"] == 0.98


def test_salvage_drops_a_head_incomplete_reply_entirely():
    aug = LocalLLMAugmentation()
    # Object 1 is cut mid-key: no complete object exists, so nothing stores
    # (the same nothing as before — never a half-fact).
    assert aug._parse_response(REAL_TRUNCATED_HEAD_CUT) == []


def test_salvage_cuts_at_every_truncation_face():
    aug = LocalLLMAugmentation()
    done = '{"subject": "s%d", "predicate": "p", "object": "o%d", "confidence": 1.0}'
    tail = ", {\"subject\": \"cut"
    faces = {
        "mid-value": done % (1, 1) + ', {"subject": "a", "object": "tru',
        "mid-key": done % (1, 1) + ', {"subje',
        "after-comma": done % (1, 1) + ", ",
        "after-object": done % (1, 1),
        "trailing-newline": done % (1, 1) + ",\n  {\"subject\"",
        "many-then-tail": ",".join(done % (i, i) for i in range(12)) + tail,
    }
    for name, body in faces.items():
        parsed = aug._parse_response("[" + body)  # head-cut: no closer arrives
        expected = 12 if name == "many-then-tail" else 1
        assert len(parsed) == expected, (name, len(parsed))
        assert all("subject" in m["metadata"] and m["content"] for m in parsed), name


def test_salvage_works_inside_an_open_fence_and_after_reasoning():
    aug = LocalLLMAugmentation()
    head = ('[{"subject": "hscc", "predicate": "uses", "object": "kanban", '
            '"confidence": 0.9}, {"subject": "trunc',)
    assert [m["content"] for m in aug._parse_response(f"```json\n{head}")] == \
        ["hscc uses kanban"]
    assert [m["content"] for m in aug._parse_response(
        f"Extracting facts now:\n{head}")] == ["hscc uses kanban"]


def test_salvage_never_invents_a_fact_from_prose():
    aug = LocalLLMAugmentation()
    assert aug._parse_response("I could not extract any facts.") == []
    assert aug._parse_response("[not json at all") == []
    assert aug._parse_response('[{"subject": "unclosed') == []


def test_extraction_budget_defaults_clear_the_measured_truncation():
    # max_tokens=2048 is what truncated the 18 logged replies; the default now
    # carries headroom, and the timeout rises with it (augmentation is a
    # background write — a generous ceiling is cheap, a short one loses facts).
    from memori_byodb.local_augmentation import LocalAugmentationConfig

    cfg = LocalAugmentationConfig()
    assert cfg.max_tokens == 8192
    assert cfg.timeout_seconds == 300


def test_plugins_dir_stays_off_the_test_sys_path():
    # Reviewer-measured: ~/.hermes/plugins/google is a REGULAR package, and a
    # plugins root on sys.path shadows the installed google.protobuf (which the
    # memori SDK's import chain needs). The suite's conftest puts only the
    # plugin dir itself on sys.path; this pins that no runner grew the plugins
    # root onto the path behind our back.
    import os

    assert os.path.expanduser("~/.hermes/plugins") not in sys.path


def test_process_writes_conversation_messages_and_facts():
    """Regression: capture must land conversation + message + fact rows."""
    aug = LocalLLMAugmentation()

    async def fake_llm(system_prompt, user_prompt):
        return (
            '[{"subject": "user", "predicate": "prefers", "object": "tea", '
            '"confidence": 0.9}]'
        )

    aug._call_local_llm = fake_llm
    embedded: list[tuple] = []

    def fake_embed(texts, model):
        embedded.append((list(texts), model))
        return [[0.1, 0.2, 0.3] for _ in texts]

    aug._embed = fake_embed

    ctx = _Ctx(_Payload(
        conversation_id="session-abc",
        entity_id="entity-1",
        process_id="process-1",
        conversation_messages=[_Msg("user", "hi"), _Msg("assistant", "hello")],
    ))
    driver = _Driver()

    async def go():
        await aug.process(ctx, driver)
        if aug._session is not None:
            await aug._session.close()

    _run(go())

    # Entity resolvance.
    assert driver.entity_creates == ["entity-1"]
    # Conversation created once with the session id + timeout.
    assert driver.conversation_creates == [("session-abc", 30)]
    # Both messages written to the conversation.
    assert len(driver.message_creates) == 2
    assert driver.message_creates[0] == (10, "user", "text", "hi")
    assert driver.message_creates[1] == (10, "assistant", "text", "hello")
    # Facts written, linked to the conversation (id 10).
    assert len(driver.fact_creates) == 1
    entity_id, facts, embeddings, conv_id = driver.fact_creates[0]
    assert entity_id == 1
    assert facts == ["user prefers tea"]
    assert conv_id == 10
    # Every fact carries its embedding, made with the recall model: a fact with
    # no embedding makes memori.recall refuse every query (missing_embedding_data).
    assert embeddings == [[0.1, 0.2, 0.3]]
    assert embedded == [(["user prefers tea"], "all-MiniLM-L6-v2")]
    # Context kept for downstream use.
    assert ctx.data["memories"][0]["content"] == "user prefers tea"


def _capture_with_embedder(embed) -> _Driver:
    aug = LocalLLMAugmentation()

    async def fake_llm(system_prompt, user_prompt):
        return '[{"subject": "user", "predicate": "prefers", "object": "tea"}]'

    aug._call_local_llm = fake_llm
    aug._embed = embed
    ctx = _Ctx(_Payload(
        conversation_id="session-abc",
        entity_id="entity-1",
        process_id="process-1",
        conversation_messages=[_Msg("user", "hi"), _Msg("assistant", "hello")],
    ))
    driver = _Driver()

    async def go():
        await aug.process(ctx, driver)
        if aug._session is not None:
            await aug._session.close()

    _run(go())
    return driver


def test_embedding_failure_stores_no_unembedded_facts():
    """An embedding failure must not write facts with no embedding, which would
    break recall for every later query; the conversation is still kept."""

    def boom(texts, model):
        raise RuntimeError("fastembed model unavailable")

    driver = _capture_with_embedder(boom)
    assert driver.fact_creates == []
    assert len(driver.message_creates) == 2


def test_empty_embedding_result_stores_no_facts():
    driver = _capture_with_embedder(lambda texts, model: [[] for _ in texts])
    assert driver.fact_creates == []


def test_process_noop_without_conversation_messages():
    aug = LocalLLMAugmentation()

    async def fake_llm(system_prompt, user_prompt):  # pragma: no cover
        raise AssertionError("should not be called")

    aug._call_local_llm = fake_llm
    ctx = _Ctx(_Payload(
        conversation_id="session-abc",
        entity_id="entity-1",
        process_id="process-1",
        conversation_messages=[],
    ))
    driver = _Driver()

    async def go():
        await aug.process(ctx, driver)

    _run(go())
    # No writes, no LLM call.
    assert driver.entity_creates == []
    assert driver.conversation_creates == []
    assert driver.fact_creates == []


class _SilentError(Exception):
    """Mirrors the measured failure shape: str() renders nothing."""

    def __str__(self) -> str:
        return ""

    def __repr__(self) -> str:
        return "_SilentError(proxy connection reset)"


class _HostileError(Exception):
    """Mirrors aiohttp.ClientConnectorError: str() itself can raise
    (AttributeError off a missing connection key)."""

    def __str__(self) -> str:
        raise AttributeError("_conn_key")


def test_format_exc_renders_class_and_repr_when_str_is_empty():
    assert la._format_exc(_SilentError()) == \
        "_SilentError: _SilentError(proxy connection reset)"


def test_format_exc_keeps_normal_messages_with_class_prefix():
    assert la._format_exc(ValueError("boom")) == "ValueError: boom"


def test_format_exc_survives_a_str_that_raises():
    rendered = la._format_exc(_HostileError())
    assert rendered.startswith("_HostileError:")
    assert rendered != "_HostileError: "


def test_augmentation_failure_log_line_names_the_exception(caplog):
    """The empty-'Local LLM augmentation failed:' lines of the 2026-12-21
    outage: the log record must carry the exception CLASS even when the
    exception's own text is empty."""

    class _FakeSession:
        def post(self, url, **kwargs):
            raise _SilentError()

    aug = LocalLLMAugmentation()
    aug._session = _FakeSession()
    with caplog.at_level("ERROR", logger="memori_byodb.local_augmentation"):
        assert _run(aug._call_local_llm("sys", "user")) is None
    lines = [r.getMessage() for r in caplog.records
             if "Local LLM augmentation failed" in r.getMessage()]
    assert lines, caplog.text
    assert "_SilentError" in lines[0]


def test_embedding_failure_log_line_names_the_exception(caplog):
    with caplog.at_level("ERROR", logger="memori_byodb.local_augmentation"):
        _capture_with_embedder(lambda texts, model: (_ for _ in ()).throw(
            _SilentError()))
    lines = [r.getMessage() for r in caplog.records
             if "Fact embedding failed" in r.getMessage()]
    assert lines, caplog.text
    assert "_SilentError" in lines[0]


def _ctx_turn(session_id: str) -> _Ctx:
    return _Ctx(_Payload(
        conversation_id=session_id,
        entity_id="entity-1",
        process_id="process-1",
        conversation_messages=[_Msg("user", f"u-{session_id}"),
                               _Msg("assistant", f"a-{session_id}")],
    ))


def _drive(aug: LocalLLMAugmentation, ctx: _Ctx, driver: _Driver) -> None:
    """One process() call as the SDK worker would make it.

    ``_session`` gets a sentinel, not a real ClientSession: every LLM seam
    below is stubbed, so the session is never touched — and a real session
    bound to one asyncio.run loop would leak across the next turn's loop.
    """
    aug._session = object()

    async def go():
        await aug.process(ctx, driver)

    _run(go())


_REPLY = ('[{"subject": "user", "predicate": "prefers", "object": "coffee", '
          '"confidence": 0.9}]')


@pytest.mark.parametrize("exc", [
    aiohttp.ClientConnectionError(),
    # The hostile one: str() and repr() raise AttributeError off its absent
    # connection key — _format_exc must not choke on the way to classifying.
    aiohttp.ClientConnectorError(None, OSError("refused")),
    aiohttp.ServerDisconnectedError(),
    aiohttp.ServerTimeoutError(),
    TimeoutError(),
])
def test_connection_shaped_errors_raise_the_retryable_marker(exc):
    class _Down:
        def post(self, url, **kwargs):
            raise exc

    aug = LocalLLMAugmentation()
    aug._session = _Down()  # sentinel: only .post is exercised
    with pytest.raises(la.AugmentationConnectionError):
        _run(aug._call_local_llm("sys", "user"))


def test_non_connection_error_is_not_spooled():
    """A ValueError from the call is NOT retryable-shaped: the turn is not
    spooled (only connection errors are) and the failure stays swallowed."""

    class _Bad:
        def post(self, url, **kwargs):
            raise ValueError("bad json")

    aug = LocalLLMAugmentation()
    aug._session = _Bad()
    driver = _Driver()
    _drive(aug, _ctx_turn("s1"), driver)
    assert aug._spool == []
    assert driver.conversation_creates == []
    assert driver.fact_creates == []


def test_failed_turn_spools_survives_outage_and_drains_on_recovery():
    """One full failure cycle, measured shape of the 2026-12-21 outage:
    two turns fail on a connection error, the third reaches the endpoint —
    and the two spooled turns must land, not just the third."""
    aug = LocalLLMAugmentation()
    calls = {"n": 0}

    async def llm(system_prompt, user_prompt):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise la.AugmentationConnectionError("TimeoutError:")
        return _REPLY

    aug._call_local_llm = llm
    aug._embed = lambda texts, model: [[0.1, 0.2] for _ in texts]
    driver = _Driver()

    _drive(aug, _ctx_turn("s1"), driver)
    _drive(aug, _ctx_turn("s2"), driver)
    assert driver.conversation_creates == []
    assert driver.fact_creates == []
    assert [e.payload.conversation_id for e in aug._spool] == ["s1", "s2"]

    _drive(aug, _ctx_turn("s3"), driver)

    # Current turn extracts first, then the spool drains in FIFO order.
    assert driver.conversation_creates == [("s3", 30), ("s1", 30), ("s2", 30)]
    assert len(driver.fact_creates) == 3
    assert all(f[1] == ["user prefers coffee"] for f in driver.fact_creates)
    assert aug._spool == []
    assert calls["n"] == 5  # 2 failed + 1 current + 2 drain replays


def test_spool_drain_retries_are_attempt_capped_and_bounded():
    """An entry whose endpoint never recovers is dropped after
    SPOOL_MAX_ATTEMPTS drain tries — the spool cannot loop forever."""
    aug = LocalLLMAugmentation()
    outcomes = ["F", "S", "F", "S", "F", "S", "F", "S"]

    async def llm(system_prompt, user_prompt):
        outcome = outcomes.pop(0)
        if outcome == "F":
            raise la.AugmentationConnectionError("TimeoutError:")
        return _REPLY

    aug._call_local_llm = llm
    aug._embed = lambda texts, model: [[0.1, 0.2] for _ in texts]
    driver = _Driver()

    for i in range(1, 6):
        _drive(aug, _ctx_turn(f"s{i}"), driver)

    # t1 fails (spool). t2-t4 succeed, each draining once onto a dead
    # endpoint (attempts 1, 2, 3). t5's drain sees attempts == MAX and drops
    # the entry WITHOUT consuming an LLM call — the 8-outcome list drains
    # exactly and the spool never loops a ninth time.
    assert outcomes == [], outcomes
    assert aug._spool == []
    assert [c[0] for c in driver.conversation_creates] == ["s2", "s3", "s4", "s5"]


def test_spool_cap_drops_oldest(monkeypatch):
    monkeypatch.setattr(la, "SPOOL_MAX_TURNS", 2)
    aug = LocalLLMAugmentation()

    async def dead(system_prompt, user_prompt):
        raise la.AugmentationConnectionError("ClientConnectorError: refused")

    aug._call_local_llm = dead
    for i in range(4):
        _drive(aug, _ctx_turn(f"s{i}"), _Driver())

    assert [e.payload.conversation_id for e in aug._spool] == ["s2", "s3"]


class TestAugmentEndpointDefaults:
    """Augmentation defaults must target the proxy, not a single node.

    The live gateway pinned `HSCC_MEMORI_AUGMENT_URL` at one node's own vLLM
    port, which sends every augmentation call to one GPU and fails outright
    when autodown frees that node. The proxy on :4000 fronts every serving
    unit, so it balances and survives any single node going away. The model
    default matters too: `local-model` was advertised by nothing, so the
    default only ever worked when the environment overrode it.
    """

    def test_default_url_is_the_proxy_not_a_node_port(self):
        import importlib
        import os
        from unittest import mock
        with mock.patch.dict(os.environ, {}, clear=True):
            mod = importlib.reload(
                importlib.import_module("memori_byodb.local_augmentation"))
            assert mod.DEFAULT_API_URL == \
                "http://localhost:4000/v1/chat/completions"
            assert ":8000" not in mod.DEFAULT_API_URL
            assert mod.DEFAULT_MODEL == "worker-model"

    def test_env_still_wins(self):
        import importlib
        import os
        from unittest import mock
        with mock.patch.dict(
                os.environ,
                {"HSCC_MEMORI_AUGMENT_URL": "http://example.invalid/v1/chat/completions",
                 "HSCC_MEMORI_AUGMENT_MODEL": "some-other-model"},
                clear=True):
            mod = importlib.reload(
                importlib.import_module("memori_byodb.local_augmentation"))
            assert mod.DEFAULT_API_URL == \
                "http://example.invalid/v1/chat/completions"
            assert mod.DEFAULT_MODEL == "some-other-model"
        # Leave the module in its env-free default shape for other tests.
        with mock.patch.dict(os.environ, {}, clear=True):
            importlib.reload(
                importlib.import_module("memori_byodb.local_augmentation"))
