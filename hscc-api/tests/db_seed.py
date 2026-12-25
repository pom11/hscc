"""Seeding a real ``state.db`` from a test, through the public surface.

t_711a587a: this loop used to call the deprecated ``hermes_state.SessionDB``
shim's ``append_message`` — the one row verb that shim still carried. The shim
is removal-scheduled and forwards here anyway (``store.messages.append
(session_id, NewMessage.from_live(...))``), so the loop now walks that public
path DIRECTLY and takes a raw ``persistence_assembly`` store handle, not a
shim handle. Row-shape law unchanged (measured again on the port,
``docs/audits/sessiondb-port-enumeration-t_711a587a.md``): a fixed epoch
``timestamp`` round-trips (returned as a float), ``tool_name`` /
``tool_call_id`` / ``tool_calls`` round-trip verbatim, and ``append`` returns
the int row id, so a history seeded this way reads back identically to one
the shim wrote.

This module stays the ONE place in the leg that loops rows, for the reasons it
was written for:

  * Several gateway test files seed the same shape of history; several
    hand-rolled loops is several chances to drift.
  * The accepted keyword set is exactly what ``NewMessage.from_live`` reads
    off a message dict. A message carrying a key it does not read is refused
    LOUDLY here rather than silently dropped — a silently dropped
    ``tool_calls`` would seed a history that no longer has a tool call in it,
    and the assertions would then be reading a store that never had the thing
    they claim to prove.
  * A caller that wants the row ids back (the tail tests track a high-water
    id) gets them from the same call, in order.
"""
from typing import Any, Dict, Iterable, List

from hermes_gap import require_hermes_state

# Exactly the message-dict keys ``NewMessage.from_live`` reads (persistence/
# conversation/messages.py, measured on the runtime), minus ``role``, which is
# required-by-contract (``from_live`` defaults it to "unknown" — a seeded row
# with no role is a fixture bug, so this loop keeps demanding it).
_MESSAGE_KEYS = (
    "content", "tool_name", "tool_calls", "tool_call_id", "token_count",
    "finish_reason", "reasoning", "reasoning_content", "reasoning_details",
    "codex_reasoning_items", "codex_message_items", "platform_message_id",
    "observed", "effect_disposition", "api_content", "display_kind",
    "display_metadata", "message_uid", "timestamp",
)


def append_messages(store: Any, session_id: str,
                    messages: Iterable[Dict[str, Any]]) -> List[int]:
    """Append each message dict as its own row; return the row ids in order.

    ``store`` is a raw handle from ``state_db_seam.open_state_store`` (the
    public ``persistence_assembly`` write door); ``messages`` entries are the
    same dicts the test files already build (``role`` required, everything
    else optional). An unknown key is a ``KeyError`` naming the offending
    message, never a silent omission.

    Gated here (t_2f46401d) even though callers route through the seam's own
    gate: this loop is the ONE place rows are written, so the gate belongs on
    the loop, not on one of its several callers — a fresh caller that
    hand-rolls its own door cannot then skip the gate with it. The owner
    caches a successful probe, so the repeat costs nothing on the rich venv.
    """
    require_hermes_state()
    from persistence.conversation.messages import NewMessage
    ids: List[int] = []
    for index, message in enumerate(messages):
        extra = sorted(set(message) - set(_MESSAGE_KEYS) - {"role"})
        if extra:
            raise KeyError(
                f"message #{index} carries key(s) the public append path "
                f"(NewMessage.from_live) does not read: {extra}; seed the "
                f"field the tests actually mean, or drop it from the fixture"
            )
        if "role" not in message:
            raise KeyError(
                f"message #{index} has no 'role' — a seeded row with no role "
                f"is a fixture bug (from_live would default it to 'unknown')"
            )
        ids.append(store.messages.append(
            session_id, NewMessage.from_live(dict(message))))
    return ids
