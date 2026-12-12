"""Seeding a real 1.0.2 ``state.db`` from a test, through the public surface.

On Hermes 1.0.2 ``hermes_state.SessionDB`` is a thin stand-in over the storage
interface that carries ONLY the methods the plugin guide lists. Its
``__getattr__`` raises ``AttributeError`` for every other name, so the batch
write the gateway tests used to seed with — ``append_messages_batch`` — is gone
(retired private verb). The guide's public write verb is the single-row
``append_message(session_id, role, content=..., ...) -> int``.

So a "batch" is a loop over that verb. This module is the one place in the leg
that does it, for three reasons:

  * Three gateway test files seed the same shape of history; three hand-rolled
    loops is three chances to drift (and the retired-verb AttributeError is a
    leg-wide failure mode, which is exactly what this file exists to end).
  * The accepted keyword set is the 1.0.2 verb's own signature. A message dict
    carrying a key the verb does not accept is refused LOUDLY here rather than
    silently dropped by a hand-written ``**kwargs`` filter — a silently dropped
    ``tool_calls`` would seed a history that no longer has a tool call in it,
    and the backfill assertions would then be reading a store that never had
    the thing they claim to prove.
  * A caller that wants the row ids back (the tail tests track a high-water id)
    gets them from the same call, in order.

Measured on the 1.0.2 runtime (`hermes_state.append_message` ->
``store.messages.append(session_id, NewMessage.from_live(...))``): a fixed epoch
``timestamp`` round-trips (returned as a float), and ``tool_name`` /
``tool_call_id`` / ``tool_calls`` round-trip verbatim, so a history seeded this
way is read back identically to one the retired batch verb wrote.
"""
from typing import Any, Dict, Iterable, List

# Exactly the ``append_message`` keyword surface (1.0.2), minus ``role``, which
# is a positional and is required. Keep this in sync with the guide's verb —
# anything else is refused below rather than quietly dropped.
_MESSAGE_KEYS = (
    "content", "tool_name", "tool_calls", "tool_call_id", "token_count",
    "finish_reason", "reasoning", "reasoning_content", "reasoning_details",
    "codex_reasoning_items", "codex_message_items", "platform_message_id",
    "observed", "effect_disposition", "api_content", "display_kind",
    "display_metadata", "message_uid", "timestamp",
)


def append_messages(db: Any, session_id: str,
                    messages: Iterable[Dict[str, Any]]) -> List[int]:
    """Append each message dict as its own row; return the row ids in order.

    ``messages`` entries are the same dicts the test files already build
    (``role`` required, everything else optional). An unknown key is a
    ``KeyError`` naming the offending message, never a silent omission.
    """
    ids: List[int] = []
    for index, message in enumerate(messages):
        extra = sorted(set(message) - set(_MESSAGE_KEYS) - {"role"})
        if extra:
            raise KeyError(
                f"message #{index} carries key(s) the 1.0.2 append_message "
                f"verb does not accept: {extra}; seed the field the tests "
                f"actually mean, or drop it from the fixture"
            )
        kwargs = {key: message[key] for key in _MESSAGE_KEYS if key in message}
        ids.append(db.append_message(session_id, message["role"], **kwargs))
    return ids
