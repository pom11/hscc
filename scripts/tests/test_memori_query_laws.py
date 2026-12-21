"""MT-3b Laws A/B: the prefetch query comes from the ASK, not the card template.

Two measured engine laws bound what a recall query can do:

* **truncation at the query edge** — content past ~2000 chars is invisible to
  the recall engine, so a 4-6 KB injected card is queried by its first ~2000
  chars, which for a card-shaped turn is mostly template;
* **template dominance** — queries sharing a long template prefix converge on
  the template's recall no matter how different the tails are.

The fix lives pre-query, in the plugin (the engine side is vendored and fixed
distance away):

* **Law A** — strip known scaffolding before querying: the kanban card
  preamble (title key, Assignee/Status/Workspace keys, ``## Body`` marker,
  the ``## Recent work by @…`` block, the ``work kanban task`` trailer), the
  orch-message routing wrapper (``[from …] [re: t_… ]``), and the orch-waker
  envelope (``[orch-waker] board …:`` / ``… carry on.``);
* **Law B** — what remains longer than the ~2000-char window is kept as
  head + tail (the middle of a long ask is boilerplate by construction).

Fixture pairs pin the composition the reviewer asked for: SAME template,
DIFFERENT asks => DISTINCT queries reach the engine (each recording the
``agent_recall(params)`` call, the same FakeClient surface as
``test_memori_prefetch.py``). The other half of the composition — distinct
queries yielding distinct blocks — is pinned in
``memori_byodb/tests/test_prefetch_recall_quality.py``.

Nothing here touches a live SDK, a live DB, or ``~/.hermes``: shim-dir import
(never the repo root) and a FakeClient, both per ``test_memori_prefetch.py``.
All fixtures are generic — no real profile or project names (public repo).
"""

from __future__ import annotations

import importlib
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

SANITIZE_ENV = "HSCC_MEMORI_PREFETCH_SANITIZE"
WINDOW_ENV = "HSCC_MEMORI_PREFETCH_QUERY_WINDOW"


@pytest.fixture(scope="module")
def memori_byodb():
    """The provider package via a one-symlink shim dir (repo root stays off
    sys.path — see test_memori_prefetch.py for the shadowing history)."""
    shim = Path(tempfile.mkdtemp(prefix="memori-query-laws-shim-"))
    link = shim / "memori_byodb"
    if not link.exists():
        link.symlink_to(REPO_ROOT / "memori_byodb", target_is_directory=True)
    sys.path.insert(0, str(shim))
    try:
        yield importlib.import_module("memori_byodb")
    finally:
        sys.path.remove(str(shim))


class FakeClient:
    """Records the params of every recall attempt; returns no memories
    (the block rendering is not what these tests own)."""

    def __init__(self):
        self.calls: list[dict] = []

    def agent_recall(self, params):
        self.calls.append(params)
        return {"memories": [], "count": 0}


def _provider(module, client):
    provider = module.MemoriBYODBMProvider(client=client)
    provider._project_id = "testproj"
    provider._session_id = "test-session"
    return provider


def _query_for(module, text):
    """One turn text through the plugin path -> the query the engine saw."""
    client = FakeClient()
    _provider(module, client).prefetch(text)
    assert len(client.calls) == 1, "prefetch must attempt exactly one recall"
    return client.calls[0]["query"]


# ── the shared template (the MT-3b fixture pair's common half) ──────────────
# One card-shaped turn, verbatim-shaped after a dispatcher injection: title
# key, three fixed-value keys, body, a recent-work block, a trailer. Every
# card of the template shares this skeleton; only the two {…} slots differ.

CARD_TEMPLATE = """\
# Kanban task t_cafe12: {title}

Assignee: proj-worker
Status:   running
Workspace: scratch @ ~/ws/t_cafe12

## Body
{body}

## Recent work by @proj-worker
- t_dead01 — fixed the widget pipeline (2026-12-21 09:02): shipped gasket
- t_beef02 — rotated the audit board (2026-12-21 08:11): closed stale cards

work kanban task t_cafe12\
"""

CARD_1 = CARD_TEMPLATE.format(
    title="Ingest retry window too low",
    body="The ingest worker retries at 30s but the queue drains in 80s; "
         "raise the retry window to 90s and pin the 80s drain in a test.",
)
CARD_2 = CARD_TEMPLATE.format(
    title="Rename the export tab",
    body="Rename the export queue tab to Delivery on the settings screen "
         "and update the onboarding copy to match.",
)


# ── fixture pair: same template, different asks => distinct queries ─────────

def test_same_template_different_asks_reach_the_engine_as_distinct_queries(memori_byodb):
    q1 = _query_for(memori_byodb, CARD_1)
    q2 = _query_for(memori_byodb, CARD_2)
    assert q1 != q2, (
        "same-template/different-ask turns collapsed to one query — the "
        "collapse that made two turns' recalls near-identical"
    )
    # Each query carries its own ask and NOT the other's.
    assert "retry window to 90s" in q1 and "Delivery" not in q1
    assert "Delivery" in q2 and "retry window to 90s" not in q2


def test_card_scaffolding_never_reaches_the_query(memori_byodb):
    q1 = _query_for(memori_byodb, CARD_1)
    # The card title is the ask's headline — it stays.
    assert "Ingest retry window too low" in q1
    # The fixed-value keys, the section markers, the boilerplate block and
    # the trailer are template — they go.
    for scaffold in ("Assignee:", "Status:", "Workspace:", "## Body",
                     "Recent work", "proj-worker", "work kanban task"):
        assert scaffold not in q1, f"template scaffold leaked into the query: {scaffold!r}"


# ── Law A: the two wire wrappers ─────────────────────────────────────────────

WAKER_TURN = (
    "[orch-waker] board proj: t_aaaa11 BLOCKED: needs input — Fix the widget "
    "pipeline · t_bbbb22 completed — Ship the gasket report · +3 more — "
    "review/merge/unblock as needed, then carry on."
)


def test_waker_envelope_stripped_nudge_content_kept(memori_byodb):
    q = _query_for(memori_byodb, WAKER_TURN)
    assert "[orch-waker]" not in q
    assert "review/merge/unblock as needed, then carry on" not in q
    assert "Fix the widget pipeline" in q  # the nudge content is the ask


ROUTING_TURN = (
    "[from proj-orch] re: t_aaaa11 Please confirm the deploy recipe picked "
    "up the new tag before Friday."
)


def test_routing_wrapper_stripped_body_kept(memori_byodb):
    q = _query_for(memori_byodb, ROUTING_TURN)
    assert "[from " not in q
    assert "re: t_aaaa11" not in q
    assert "deploy recipe" in q


def test_envelope_only_turn_falls_back_to_the_raw_text(memori_byodb):
    # Stripping this turn would leave nothing — a recall on a bare envelope
    # is worthless, but silently querying the empty string is NOT the
    # fail-open: the raw text is queried instead, exactly as before Laws A/B.
    turn = ("[orch-waker] board proj:  — review/merge/unblock as needed, "
            "then carry on.")
    q = _query_for(memori_byodb, turn)
    assert q == turn


# ── Law B: head + tail within the window ────────────────────────────────────

def test_long_ask_keeps_head_and_tail_within_the_window(memori_byodb):
    # Law B is a POSITIONAL trim: head + seam + tail that fills the whole
    # window (head = window - seam - tail = 1498 of 2000 here). It is not a
    # semantic ask-detector — it cannot know the leading ask stops at 66
    # chars, so the head share necessarily runs into the filler that follows
    # it. What it guarantees, and what this pins, is the SHAPE of the trim:
    # the turn's head is kept, its tail is kept (so it is a head+tail and not
    # a plain truncation), and content from the deep interior — reachable by
    # neither the head nor the tail share — is elided at a marked seam.
    head = "LEADING ASK about ingest retries at the front of a very long turn. "
    tail = "TRAILING ASK about export delivery at the very end of it."
    filler = "filler boilerplate sentence that the engine would truncate away anyway. "
    # The sentinel sits ~2200 chars in: past the 1498-char head share and
    # ~1700 chars before the 499-char tail share, so only the elided middle
    # can reach it.
    middle = filler * 30 + "<<DEEP-MIDDLE-SENTINEL>> " + filler * 30
    assert len(head) + len(middle) + len(tail) > 2000
    q = _query_for(memori_byodb, f"{head}{middle}{tail}")
    assert len(q) <= 2000, "the engine only sees ~2000 chars — the query must fit"
    assert q.startswith(head), "Law B must keep the turn's head"
    assert q.endswith(tail), "Law B lost the tail — a plain truncation, not head+tail"
    assert "<<DEEP-MIDDLE-SENTINEL>>" not in q, (
        "the deep middle is the part that goes — a head+tail trim elides it"
    )
    assert "…" in q, "the seam marks the elision (a plain truncation would not)"


def test_window_knob_bounds_the_query(memori_byodb, monkeypatch):
    monkeypatch.setenv(WINDOW_ENV, "300")
    q = _query_for(memori_byodb, "x" * 1200)
    assert len(q) == 300


# ── pass-through and kill-switch ────────────────────────────────────────────

def test_short_plain_ask_passes_through_untouched(memori_byodb):
    q = _query_for(memori_byodb, "what did we decide about the gasket spec?")
    assert q == "what did we decide about the gasket spec?"


def test_sanitize_knob_off_restores_verbatim_query(memori_byodb, monkeypatch):
    monkeypatch.setenv(SANITIZE_ENV, "0")
    q = _query_for(memori_byodb, WAKER_TURN)
    assert q == WAKER_TURN
