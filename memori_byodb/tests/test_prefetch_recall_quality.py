"""Prefetch recall-quality pins (t_7f3acbcb).

The 06:5x/07:1x incident: two distinct orch turns received a byte-identical
5-entry block. STEP-1 replay (docs/audits/memori-recall-identity-t_7f3acbcb.md)
refuted the query-path-collapse hypothesis — the two real turn texts, fed to
this exact path, yield distinct blocks. What the replay DID pin, and what
this file holds:

* distinct queries get distinct blocks through the plugin path, and the
  recall call receives the query VERBATIM (no prefix, template or truncation
  applied here);
* every entry renders its stored date (a stale fact reads as a timestamp —
  REPORTING-TRUTH alignment: identical undated block texts were the
  incident's visible face);
* the mild recency re-rank promotes a fresh fact over a stale near-tie,
  keeps a far-more-relevant stale fact on top, and fails open to engine
  order when scores are incomparable;
* the candidate window (K x 3) only opens when weighting is on.

Hermetic: the client is a fake (no SDK, no DB, no network). The opt-in live
face is READ-ONLY against the shared store by the card's rule.

sys.path hygiene (reviewer-measured): the deployed ``~/.hermes/plugins``
root holds a REGULAR package ``google`` that shadows ``google.protobuf``
for any process whose path contains it — pinned absent below, same law the
local_augmentation suite follows for the repo root.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

from memori_byodb import (
    PREFETCH_K_DEFAULT,
    PREFETCH_RECENCY_ENV,
    RECENCY_CANDIDATE_WINDOW,
    MemoriBYODBMProvider,
    _parse_created,
    _rank_by_recency,
)


class _FakeClient:
    """Records recall params; returns scripted memories per call."""

    def __init__(self, memories_fn):
        self.calls: list[dict] = []
        self._memories_fn = memories_fn

    def agent_recall(self, params):
        self.calls.append(params)
        return {"memories": self._memories_fn(params)}


def _provider(memories_fn):
    return MemoriBYODBMProvider(client=_FakeClient(memories_fn))


def _echo_memories(params):
    """Distinct query -> distinct content: no collapse may survive render."""
    q = params["query"]
    return [
        {"content": f"fact-one about {q[:16]}", "rank_score": 0.90,
         "date_created": "2026-12-20 10:00:00"},
        {"content": f"fact-two about {q[:16]}", "rank_score": 0.80,
         "date_created": "2026-12-20 10:00:00"},
    ]


def test_distinct_queries_get_distinct_blocks_and_query_is_verbatim(monkeypatch):
    # Engine order face: the isolation pin must not be entangled with the
    # re-rank, so weighting is off here.
    monkeypatch.setenv(PREFETCH_RECENCY_ENV, "0")
    provider = _provider(_echo_memories)
    query_a = "reporting truth self-audit doctor rows"
    query_b = "pontaje flutter baseline dart analyze"
    block_a = provider.prefetch(query_a)
    block_b = provider.prefetch(query_b)

    assert block_a and block_b
    assert block_a != block_b
    assert f"about {query_a[:16]}".rstrip() in block_a
    assert f"about {query_b[:16]}".rstrip() in block_b

    client = provider._client
    assert [c["query"] for c in client.calls] == [query_a, query_b]


def test_candidate_window_tracks_recency_knob(monkeypatch):
    provider_on = _provider(_echo_memories)
    provider_on.prefetch("window probe")
    assert provider_on._client.calls[0]["limit"] == (
        PREFETCH_K_DEFAULT * RECENCY_CANDIDATE_WINDOW
    )

    monkeypatch.setenv(PREFETCH_RECENCY_ENV, "0")
    provider_off = _provider(_echo_memories)
    provider_off.prefetch("window probe")
    assert provider_off._client.calls[0]["limit"] == PREFETCH_K_DEFAULT


def test_entries_render_dates_off_and_on(monkeypatch):
    monkeypatch.setenv(PREFETCH_RECENCY_ENV, "0")

    def memories(params):
        return [
            {"content": "health check 04:23 all green", "rank_score": 0.82,
             "date_created": "2026-12-21 02:25:11"},
            {"content": "undated fact", "rank_score": 0.50},
        ]

    block = _provider(memories).prefetch("anything")
    lines = block.splitlines()
    assert lines[1] == "- [2026-12-21 02:25] health check 04:23 all green"
    assert lines[2] == "- undated fact"


def test_recency_promotes_fresh_near_tie_and_respects_margin():
    now = datetime(2026, 12, 21, 12, 0, 0)
    stale = (0.80, now - timedelta(days=9), "stale cluster entry")
    fresh = (0.68, now - timedelta(minutes=5), "fresh entry")
    ranked = _rank_by_recency([stale, fresh], now=now)
    assert ranked[0][2] == "fresh entry"

    # A far-more-relevant stale fact still wins: the bonus is mild by
    # design (max +25%), the near-tie breaker only.
    dominant = (0.99, now - timedelta(days=9), "stale but dominant")
    weak_fresh = (0.50, now, "fresh but weak")
    ranked = _rank_by_recency([dominant, weak_fresh], now=now)
    assert ranked[0][2] == "stale but dominant"


def test_recency_fails_open_without_comparable_scores():
    untouched = [(None, datetime(2026, 1, 1), "a"), (0.5, None, "b")]
    assert _rank_by_recency(list(untouched)) == untouched


def test_parse_created_shapes():
    assert _parse_created("2026-12-21 02:25:11") == datetime(2026, 12, 21, 2, 25, 11)
    assert _parse_created("2026-12-21T02:25:11") == datetime(2026, 12, 21, 2, 25, 11)
    assert _parse_created("2026-12-21") == datetime(2026, 12, 21, 0, 0)
    assert _parse_created(datetime(2026, 5, 1, 3, 4, 5)) == datetime(2026, 5, 1, 3, 4, 5)
    assert _parse_created("yesterday") is None
    assert _parse_created(None) is None
    assert _parse_created("") is None


def test_plugins_root_stays_off_sys_path():
    # ~/.hermes/plugins/google is a REGULAR PACKAGE: on the path it shadows
    # google.protobuf (reviewer-measured). Nothing in this leg may add it.
    plugins_root = str(Path.home() / ".hermes" / "plugins")
    assert plugins_root not in sys.path
