"""Memory augmentation backed by a local OpenAI-compatible LLM (e.g. the
cluster orchestrator) instead of a cloud API — keeps memory fully offline.

Endpoint + model are read from the environment so no host/topology is baked in:
  HSCC_MEMORI_AUGMENT_URL   chat-completions URL (default: the local proxy on
                            :4000, which load-balances across every serving
                            unit — NOT a single node's :8000, which pins
                            augmentation to one GPU and breaks outright when
                            autodown frees that node)
  HSCC_MEMORI_AUGMENT_MODEL model name served at that URL (default:
                            worker-model, the role alias every serving unit
                            advertises)
  HSCC_MEMORI_EMBED_MODEL   local fastembed model the facts are embedded with
                            (default: all-MiniLM-L6-v2, the memori SDK's own
                            default, which recall embeds the query with)
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any

import aiohttp

logger = logging.getLogger(__name__)

# Generic, env-overridable defaults — point at whatever local LLM you serve.
# The proxy (:4000), not a node's own vLLM port (:8000): the proxy fronts every
# serving unit, so augmentation balances and survives any single node going
# away. `worker-model` over `local-model` because the role alias is actually
# advertised by the fleet — `local-model` was served by nothing, so the default
# only ever worked when the env overrode it.
DEFAULT_API_URL = os.environ.get(
    "HSCC_MEMORI_AUGMENT_URL", "http://localhost:4000/v1/chat/completions")
DEFAULT_MODEL = os.environ.get("HSCC_MEMORI_AUGMENT_MODEL", "worker-model")
# Must match the model memori.recall embeds the query with (the SDK's
# Config.embeddings.model): a fact embedded with another model has another
# dimension and cannot be compared.
DEFAULT_EMBED_MODEL = os.environ.get("HSCC_MEMORI_EMBED_MODEL", "all-MiniLM-L6-v2")


def _format_exc(exc: BaseException) -> str:
    """``Class: message`` — and never an empty tail.

    Measured (t_25592174, 2026-12-21 proxy outage): ``f"...failed: {exc}"``
    logged the header with NOTHING after the colon, all morning — several
    aiohttp connection errors have ``str() == ''`` (and at least one,
    ClientConnectorError, can raise from its own ``__str__`` when its
    connection key is absent). The class name alone separates
    'ServerTimeoutError' from 'ServerDisconnectedError' from 'TimeoutError'
    in the log, which is exactly the distinction the outage triage needed.
    """
    try:
        text = str(exc)
    except Exception:
        text = ""
    if text:
        return f"{type(exc).__name__}: {text}"
    try:
        return f"{type(exc).__name__}: {exc!r}"
    except Exception:
        return f"{type(exc).__name__}: <unprintable>"


class AugmentationConnectionError(Exception):
    """The augmentation endpoint was unreachable/timed out.

    Retryable: the same prompt extracts fine once the endpoint is back,
    which is why a failed turn is spooled rather than dropped. Everything
    else (bad response, non-200) is a real failure and is NOT retried.
    """


# Bounded retry spool (t_25592174). During the 2026-12-21 proxy outage
# (07:04-08:52) EVERY turn's extraction failed on a connection error and was
# dropped: nothing was stored during the outage and nothing was re-attempted
# after recovery. A connection-shaped failure is recoverable, so the turn is
# spooled and re-extracted once a later turn reaches the endpoint. The spool
# is BOUNDED twice over: at most SPOOL_MAX_TURNS turns are held (the oldest
# are dropped and counted when an outage outlasts the cap), and each held
# turn is re-attempted at most SPOOL_MAX_ATTEMPTS times, so a spool can
# neither grow past the cap nor loop forever against a permanently-dead
# endpoint. process() runs on the SDK augmentation manager's single worker,
# so the spool needs no lock.
SPOOL_MAX_TURNS = 20
SPOOL_MAX_ATTEMPTS = 3


@dataclass
class _SpooledTurn:
    payload: Any
    attempts: int = 0


def sdk_embed(texts: list[str], model: str) -> list[list[float]]:
    """Embed with the memori SDK's local fastembed model (no network)."""
    from memori.embeddings import embed_texts

    return embed_texts(texts, model=model)


@dataclass
class LocalAugmentationConfig:
    """Configuration for local LLM-based augmentation."""
    api_url: str = DEFAULT_API_URL
    model: str = DEFAULT_MODEL
    # 2048 truncated whole fact lists at max_tokens: 18 gateway-logged
    # "No fact list in LLM response" failures over 12-20/21 against 29
    # successes, each logged reply a valid list whose tail was cut mid-value.
    # A 20-message conversation extracts 15-20 facts, comfortably past 2048
    # tokens. 8192 costs nothing unspent. The timeout rises with it: a longer
    # completion needs longer to generate, and augmentation is a background
    # capture write, so a generous ceiling is cheap and a short one loses facts.
    max_tokens: int = 8192
    temperature: float = 0.3
    timeout_seconds: int = 300
    embed_model: str = DEFAULT_EMBED_MODEL


class LocalLLMAugmentation:
    """Uses our local orchestrator LLM for conversation fact extraction.
    
    Replaces the cloud-based AdvancedAugmentation with a call to a local
    OpenAI-compatible LLM endpoint (e.g. the cluster orchestrator).
    """

    def __init__(self, config: LocalAugmentationConfig | None = None) -> None:
        self.config = config or LocalAugmentationConfig()
        self._session: aiohttp.ClientSession | None = None
        self._embed = sdk_embed
        self._spool: list[_SpooledTurn] = []

    async def __aenter__(self) -> "LocalLLMAugmentation":
        self._session = aiohttp.ClientSession()
        return self

    async def __aexit__(self, *args: Any) -> None:
        if self._session:
            await self._session.close()
            self._session = None

    async def process(self, ctx, driver) -> None:
        """Run augmentation using our local orchestrator LLM.
        
        Modified from SDK's AdvancedAugmentation.process() to call local LLM.
        This method modifies ctx in-place (same pattern as SDK).

        A turn whose extraction fails on a CONNECTION error is spooled for a
        bounded retry (see SPOOL_MAX_TURNS) instead of dropped, and a turn
        that reaches the endpoint drains whatever an outage spooled before it.
        """
        if not self._session:
            # Create the aiohttp session lazily, inside the running event loop —
            # it cannot be created at __init__ (sync, no loop), which previously
            # forced a silent fallback to the cloud augmentation.
            self._session = aiohttp.ClientSession()
        if not ctx.payload.conversation_messages:
            return

        try:
            memories = await self._extract_turn(ctx.payload, driver)
        except AugmentationConnectionError as exc:
            self._spool_turn(ctx.payload)
            logger.warning("Turn '%s' spooled for retry: %s",
                           getattr(ctx.payload, "conversation_id", "?"),
                           _format_exc(exc))
            return
        if memories is not None:
            # Same contract as before: only a non-empty list enters ctx.data
            # (the SDK manager reads it downstream).
            if memories:
                ctx.data["memories"] = memories
            # The endpoint just answered — this is the "next successful turn"
            # moment to re-extract whatever an earlier outage spooled.
            await self._drain_spool(driver)

    async def _extract_turn(self, payload, driver) -> list[dict[str, Any]] | None:
        """Extract and persist one turn's facts.

        Returns the parsed memories (possibly empty) once the endpoint
        answered, None on a non-connection failure, and raises
        AugmentationConnectionError when the endpoint was unreachable —
        the caller decides whether the turn is retryable.
        """
        # Build prompt for fact extraction
        system_prompt = self._build_system_prompt()
        user_prompt = self._build_user_prompt(payload)

        # Call local LLM
        response = await self._call_local_llm(system_prompt, user_prompt)
        if not response:
            return None

        # Parse response into memories
        memories = self._parse_response(response)
        if not memories:
            # Same as before: an extraction with no facts writes no rows.
            return memories

        # Persist captured facts + conversation directly via the driver.
        #
        # The SDK's AdvancedAugmentation._schedule_* helpers are a poor fit
        # here: _schedule_entity_writes takes a `Memories` object (not the
        # list of plain dicts `_parse_response` returns) and, more
        # importantly, none of the helpers ever create the conversation or
        # message rows — and the payload's `conversation_id` is a session
        # *string*, not the numeric conversation row id those helpers
        # expect. So we bypass them and write the rows ourselves. This is
        # what makes capture actually land rows in memori_conversation /
        # memori_conversation_message / memori_entity_fact.
        fact_texts = [m["content"] for m in memories]

        # 1. Ensure the entity exists (idempotent by external_id).
        entity_id = driver.entity.create(payload.entity_id)

        # 2. Create/reuse the conversation for this session and write its
        #    messages. conversation.create returns the numeric row id.
        conversation_id = None
        session_id = payload.conversation_id
        if session_id:
            conversation_id = driver.conversation.create(session_id, 30)
            if conversation_id:
                for msg in payload.conversation_messages or []:
                    m_role = getattr(msg, "role", None)
                    m_content = getattr(msg, "content", None)
                    if m_role and m_content:
                        driver.conversation.message.create(
                            conversation_id,
                            m_role,
                            getattr(msg, "type", "text") or "text",
                            m_content,
                        )

        # 3. Embed the facts, then write them linked to the conversation via
        #    mentions. A fact stored without an embedding is not just
        #    unfindable: memori.recall refuses the whole query
        #    (missing_embedding_data), so an embedding failure writes no facts.
        fact_embeddings = None
        if fact_texts:
            try:
                fact_embeddings = self._embed(fact_texts, self.config.embed_model)
            except Exception as exc:
                logger.error("Fact embedding failed; %d facts not stored: %s",
                             len(fact_texts), _format_exc(exc))
            if fact_embeddings is not None and (
                    len(fact_embeddings) != len(fact_texts) or not all(fact_embeddings)):
                logger.error("Fact embedding returned an empty or short result; facts not stored")
                fact_embeddings = None
        if entity_id and fact_texts and conversation_id and fact_embeddings:
            driver.entity_fact.create(
                entity_id, fact_texts, fact_embeddings, conversation_id
            )

        logger.info(f"Local augmentation extracted {len(memories)} facts")
        return memories

    def _spool_turn(self, payload: Any) -> None:
        """Hold a connection-failed turn for retry — bounded, oldest first out."""
        self._spool.append(_SpooledTurn(payload=payload))
        overflow = len(self._spool) - SPOOL_MAX_TURNS
        if overflow > 0:
            del self._spool[:overflow]
            logger.warning(
                "Augmentation spool full (%d turns); dropped %d oldest "
                "un-extracted turns", SPOOL_MAX_TURNS, overflow)

    async def _drain_spool(self, driver) -> None:
        """Re-extract spooled turns, newest kept on a renewed failure.

        Stops at the first connection error — the endpoint that just flaked
        is unlikely to answer for the rest of the drain. Every re-attempt
        costs an attempt, so an entry that never recovers is dropped after
        SPOOL_MAX_ATTEMPTS and cannot loop.
        """
        if not self._spool:
            return
        pending = self._spool
        self._spool = []
        drained = 0
        for idx, entry in enumerate(pending):
            if entry.attempts >= SPOOL_MAX_ATTEMPTS:
                logger.warning("Dropping spooled turn '%s' after %d retry attempts",
                               getattr(entry.payload, "conversation_id", "?"),
                               entry.attempts)
                continue
            entry.attempts += 1
            try:
                await self._extract_turn(entry.payload, driver)
            except AugmentationConnectionError as exc:
                logger.warning(
                    "Spool drain hit a connection error; %d turns stay spooled: %s",
                    len(pending) - idx, _format_exc(exc))
                self._spool = pending[idx:]
                return
            drained += 1
        if drained:
            logger.info("Augmentation spool drained %d spooled turns", drained)

    def _build_system_prompt(self) -> str:
        return """You are a knowledge extraction engine. Given a conversation between a user and assistant, extract all persistent facts worth remembering.

RULES:
1. Extract ONLY factual information, not opinions or transient chat
2. Focus on: decisions made, preferences stated, project details, technical facts, constraints, prior outcomes, user info
3. Each fact must be: self-contained, verifiable, useful for future recall
4. Group related facts about the same subject
5. DO NOT extract: greetings, casual chat, tool outputs, code snippets (unless they encode a fact)

Respond with ONLY a JSON array of facts. Each fact has:
- "subject": what the fact is about (person, project, tool, concept)
- "predicate": the relationship or action
- "object": what is true about the subject
- "confidence": 0.0-1.0 (how certain we are)

Example output:
[
  {"subject": "user", "predicate": "prefers", "object": "concise responses with no fluff", "confidence": 0.95},
  {"subject": "project", "predicate": "runs on", "object": "DGX Spark GPU cluster", "confidence": 1.0}
]

CRITICAL: Return ONLY the JSON array, nothing else. No markdown, no explanation."""

    def _build_user_prompt(self, payload) -> str:
        # Format conversation
        msgs = []
        for msg in payload.conversation_messages:
            role = getattr(msg, "role", "unknown")
            content = getattr(msg, "content", "")
            if content:
                msgs.append(f"[{role}]: {content}")

        system_content = getattr(payload, "system_prompt", "") or ""

        prompt = "Extract facts from this conversation.\n\n"
        if system_content:
            prompt += f"System context: {system_content[:500]}\n\n"
        prompt += "Conversation:\n" + "\n".join(msgs[-20:])  # Last 20 messages
        prompt += "\n\nRespond with JSON only."
        return prompt

    async def _call_local_llm(self, system_prompt: str, user_prompt: str) -> str | None:
        """Call our orchestrator's Qwen3.6 LLM."""
        try:
            async with self._session.post(
                self.config.api_url,
                json={
                    "model": self.config.model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    "max_tokens": self.config.max_tokens,
                    "temperature": self.config.temperature,
                    "top_p": 0.95,
                    "extra_body": {
                        "reasoning": {"enable": False}
                    }
                },
                timeout=aiohttp.ClientTimeout(total=self.config.timeout_seconds)
            ) as resp:
                if resp.status != 200:
                    logger.error(f"LLM call failed: {resp.status}")
                    return None
                data = await resp.json()

                # Qwen3-Coder returns content in reasoning field when content is null
                choice = data.get("choices", [{}])[0]
                message = choice.get("message", {})
                content = message.get("content") or ""
                reasoning = message.get("reasoning") or ""

                # Use reasoning when content is empty (Qwen3-Coder behavior)
                return content or reasoning

        except (aiohttp.ClientConnectionError, TimeoutError) as exc:
            # Connection-shaped failure (refused/reset/disconnected/timeout —
            # ServerTimeoutError subclasses both). These str() to '' or near-
            # nothing often enough that the class name goes into the message
            # via _format_exc; then the classification is RE-RAISED so
            # process() spools the turn instead of losing it.
            logger.warning("Local LLM augmentation unreachable: %s",
                           _format_exc(exc))
            raise AugmentationConnectionError(_format_exc(exc)) from exc
        except Exception as exc:
            logger.error("Local LLM augmentation failed: %s", _format_exc(exc),
                         exc_info=True)
            return None

    def _parse_response(self, response: str) -> list[dict[str, Any]]:
        """Parse LLM response into memories (entity facts).

        The fact list is found wherever the model put it: bare, inside a
        ```json fence (closed or not), or after reasoning text. A reply with no
        parseable list stores NOTHING. It used to store the whole reply as one
        "Extraction: ..." fact, which filled memory with the model's reasoning
        and unparsed JSON (376 of 3068 live facts on 2026-11-21).
        """
        facts = self._extract_fact_list(response)
        if facts is None:
            logger.warning(f"No fact list in LLM response; nothing stored: {response.strip()[:200]}")
            return []

        memories = []
        for fact in facts:
            if not isinstance(fact, dict):
                continue
            subject = str(fact.get("subject", ""))
            predicate = str(fact.get("predicate", ""))
            obj = str(fact.get("object", ""))
            try:
                confidence = float(fact.get("confidence", 0.8))
            except (TypeError, ValueError):
                confidence = 0.8

            if not subject or not obj:
                continue

            memories.append({
                "content": f"{subject} {predicate} {obj}",
                "metadata": {
                    "subject": subject,
                    "predicate": predicate,
                    "object": obj,
                    "confidence": confidence,
                    "extraction_method": "local_llm",
                }
            })
        return memories

    @staticmethod
    def _extract_fact_list(response: str) -> list | None:
        """The JSON array in ``response``, or None when there is none."""
        text = response.strip()
        candidates = [text]
        fence = re.search(r"```(?:json)?\s*(.*?)(?:```|$)", text, re.DOTALL)
        if fence:
            candidates.append(fence.group(1).strip())
        start, end = text.find("["), text.rfind("]")
        if start != -1 and end > start:
            candidates.append(text[start:end + 1])
        for candidate in candidates:
            try:
                value = json.loads(candidate)
            except json.JSONDecodeError:
                continue
            if isinstance(value, list):
                return value
        # No candidate parses whole. If a list STARTS, salvage its complete
        # leading objects instead of discarding the reply: a truncation at
        # max_tokens kills only the object cut mid-way, and every object
        # before it was generated complete and valid. (Measured 2026-12-20/21:
        # 18 such replies were thrown away whole.)
        start = text.find("[")
        if start != -1:
            salvaged = LocalLLMAugmentation._salvage_complete_objects(text[start:])
            if salvaged:
                logger.warning(
                    "Fact list truncated mid-tail; salvaged %d complete object(s), "
                    "dropped the rest", len(salvaged))
                return salvaged
        return None

    @staticmethod
    def _salvage_complete_objects(text: str) -> list | None:
        """Every complete JSON object at the head of a truncated ``[...]`` list.

        Walks the array from the first ``{`` with ``raw_decode`` and stops at
        the first object that does not parse whole — the tail. The tail object
        is never included, so a truncated fragment can never be stored as a
        half-fact. Returns None when not one complete object survives (an
        empty salvage is the same nothing as no salvage, and the caller's
        warning then names the unparseable reply).
        """
        if not text.startswith("["):
            return None
        decoder = json.JSONDecoder()
        objects: list = []
        idx, n = 1, len(text)
        while True:
            while idx < n and text[idx] in " \t\r\n,":
                idx += 1
            if idx >= n or text[idx] != "{":
                break
            try:
                obj, end = decoder.raw_decode(text, idx)
            except json.JSONDecodeError:
                break  # tail cut mid-object — drop it and stop
            objects.append(obj)
            idx = end
        return objects or None
