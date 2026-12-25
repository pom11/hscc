"""Hermetic tests for the memori_byodb provider's turn-start prefetch (t_cfebe1ac).

``prefetch(query)`` auto-recalls the top-K memories for the turn's query so
each turn starts with past state in context. These tests pin its contract:

* knobs ``HSCC_MEMORI_PREFETCH_K`` / ``_MAX_CHARS`` / ``_TIMEOUT_S``, read at
  CALL time (so monkeypatch.setenv works per test), any of them 0 -> ''
  (plus ``_RECENCY``, default on -> the recall fetches the candidate window);
* the MAX_CHARS budget is a hard cap and trims WHOLE entries from the tail —
  a kept line is always exactly ``'- ' + <full entry>`` (a dated entry's
  full text is ``'[<date>] ' + <content>`` since t_7f3acbcb, undated stays
  bare);
* fail-open, absolutely: slow recall -> '' (on timeout), raising recall ->
  '', blank query -> '' (and no recall attempted), K=0 -> '' (no recall
  attempted), no client -> ''.

Nothing here touches a live SDK, a live DB, or ``~/.hermes``: a FakeClient
stands in for ``MemoriBYODBClient`` behind the SAME surface the
``memori_byodb_recall`` tool uses (``agent_recall(params) -> dict`` with a
``memories`` list), the entries are plain dicts, and the provider module is
imported through a one-symlink shim dir — never the repo root — the same
defence and for the same reason as ``memori_byodb/tests/test_cache_env.py``
(a repo root on ``sys.path`` is how the old top-level ``memori/`` shadowed
the installed SDK). The import is deferred to fixture time so the module
call to ``ensure_shared_cache_env()`` lands on the tmp ``HOME`` that this
dir's conftest redirects, not the operator's home.
"""

from __future__ import annotations

import importlib
import re
import shutil
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

KNOB_ENVS = (
    "HSCC_MEMORI_PREFETCH_K",
    "HSCC_MEMORI_PREFETCH_MAX_CHARS",
    "HSCC_MEMORI_PREFETCH_TIMEOUT_S",
    "HSCC_MEMORI_PREFETCH_RECENCY",
)


@pytest.fixture(scope="module")
def memori_byodb():
    """The provider package, imported the way a plugin load reaches it.

    Shim dir holding ONE symlink to memori_byodb — the repo root stays off
    sys.path (see module docstring). Module-scoped and import-deferred:
    the first test that asks for it imports it under that test's
    conftest-redirected HOME.
    """
    shim = Path(tempfile.mkdtemp(prefix="memori-prefetch-shim-"))
    link = shim / "memori_byodb"
    if not link.exists():
        link.symlink_to(REPO_ROOT / "memori_byodb", target_is_directory=True)
    sys.path.insert(0, str(shim))
    try:
        yield importlib.import_module("memori_byodb")
    finally:
        sys.path.remove(str(shim))
        # t_176572a3: memori-prefetch-shim-* leaked per session.
        shutil.rmtree(shim, ignore_errors=True)


class FakeClient:
    """Stands in for MemoriBYODBClient behind agent_recall's real surface."""

    def __init__(self, result=None, delay=0.0, raise_exc=None):
        self.result = result or {"memories": [], "count": 0}
        self.delay = delay
        self.raise_exc = raise_exc
        self.calls: list[dict] = []

    def agent_recall(self, params):
        self.calls.append(params)
        if self.delay:
            time.sleep(self.delay)
        if self.raise_exc:
            raise self.raise_exc
        return self.result


def _provider(module, client):
    provider = module.MemoriBYODBMProvider(client=client)
    # initialize() would load config and build a real client; the two
    # attributes _prefetch_block reads are set directly instead.
    provider._project_id = "testproj"
    provider._session_id = "test-session"
    return provider


def _set_knobs(monkeypatch, *, k=None, max_chars=None, timeout_s=None):
    """Start from a clean env (an operator shell may carry a knob), then set."""
    for name in KNOB_ENVS:
        monkeypatch.delenv(name, raising=False)
    if k is not None:
        monkeypatch.setenv("HSCC_MEMORI_PREFETCH_K", str(k))
    if max_chars is not None:
        monkeypatch.setenv("HSCC_MEMORI_PREFETCH_MAX_CHARS", str(max_chars))
    if timeout_s is not None:
        monkeypatch.setenv("HSCC_MEMORI_PREFETCH_TIMEOUT_S", str(timeout_s))


def _entries(n, width=60):
    return [{"content": f"entry-{i:02d} " + "x" * (width - 9)} for i in range(n)]


# ── the happy path ──────────────────────────────────────────────────────────

def test_prefetch_returns_top_k_evidence_block(memori_byodb, monkeypatch):
    _set_knobs(monkeypatch)
    # Dated entries: every entry renders its stored date (t_7f3acbcb).
    # NO rank_score -> the recency re-rank fails open to engine order
    # (see _rank_by_recency), so recall order stays pinnable here.
    dated = [
        {**e, "date_created": f"2026-01-{i + 1:02d} 09:0{i % 6}"}
        for i, e in enumerate(_entries(10))
    ]
    client = FakeClient({"memories": dated, "count": 10})
    provider = _provider(memori_byodb, client)

    block = provider.prefetch("cluster status")

    assert block.startswith(memori_byodb.PREFETCH_MARKER)
    lines = block.splitlines()
    assert len(lines) == 1 + memori_byodb.PREFETCH_K_DEFAULT  # default K=5
    # Recall-ranked order is preserved, top-K only. Dated line shape:
    # '- ' + '[<stored date per ENTRY_DATE_FORMAT>] ' + full content —
    # pin the date-prefix PATTERN, never a literal date.
    pinned = re.match(r"^- \[(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\] (.*)$", lines[1])
    assert pinned is not None, lines[1]
    assert (
        datetime.strptime(pinned.group(1), memori_byodb.ENTRY_DATE_FORMAT)
        == datetime(2026, 1, 1, 9, 0)
    )  # entry 0's own stored date, echoed back through the format
    assert pinned.group(2) == client.result["memories"][0]["content"]
    assert "entry-04" in block
    assert "entry-05" not in block

    # The tool's own recall surface, with the tool's own defaults:
    # recency default-on pays for the wider candidate window.
    assert len(client.calls) == 1
    assert client.calls[0]["query"] == "cluster status"
    assert client.calls[0]["limit"] == (
        memori_byodb.PREFETCH_K_DEFAULT * memori_byodb.RECENCY_CANDIDATE_WINDOW
    )
    assert client.calls[0]["projectId"] == "testproj"


def test_marker_frames_entries_as_evidence(memori_byodb, monkeypatch):
    """The block may carry no imperative of its own — evidence framing only."""
    _set_knobs(monkeypatch)
    provider = _provider(memori_byodb, FakeClient({"memories": _entries(1)}))

    block = provider.prefetch("anything")

    marker = block.splitlines()[0]
    assert "evidence" in marker and "not instructions" in marker
    for word in ("Use ", "Do ", "Prefer ", "Never ", "Always "):
        assert word not in marker  # declarative, not directive


# ── MAX_CHARS: hard cap, trimmed whole from the tail ────────────────────────

def test_budget_trims_whole_entries_from_the_tail(memori_byodb, monkeypatch):
    _set_knobs(monkeypatch, k=10, max_chars=400)
    full = _entries(10, width=120)
    provider = _provider(memori_byodb, FakeClient({"memories": full}))

    block = provider.prefetch("anything")

    lines = block.splitlines()
    kept = lines[1:]
    assert 0 < len(kept) < len(full)  # some kept, some trimmed
    assert len(block) <= 400  # hard cap
    # Entry boundary: every kept line is a COMPLETE full entry — a kept
    # line equals '- ' + its full content, so nothing is cut mid-entry.
    by_line = {f"- {e['content']}": e["content"] for e in full}
    for line in kept:
        assert line in by_line
    # ...and the kept ones are a prefix of the recall ranking.
    contents = [by_line[line] for line in kept]
    assert contents == [e["content"] for e in full][: len(kept)]


def test_budget_too_small_for_any_entry_returns_empty(memori_byodb, monkeypatch):
    _set_knobs(monkeypatch, max_chars=len(memori_byodb.PREFETCH_MARKER) + 4)
    provider = _provider(memori_byodb, FakeClient({"memories": _entries(3)}))

    assert provider.prefetch("anything") == ""  # marker alone is noise


# ── fail-open, the absolute contract ────────────────────────────────────────

def test_timeout_returns_empty_without_blocking(memori_byodb, monkeypatch):
    _set_knobs(monkeypatch, timeout_s=0.05)
    client = FakeClient({"memories": _entries(3)}, delay=5.0)
    provider = _provider(memori_byodb, client)

    started = time.monotonic()
    block = provider.prefetch("anything")
    elapsed = time.monotonic() - started

    assert block == ""
    # Bounded by the knob, not by the 5s recall: the slow thread is
    # abandoned (daemon=True) and dies on its own.
    assert elapsed < 2.0


def test_slow_recall_that_finishes_within_bound_still_delivers(
    memori_byodb, monkeypatch
):
    _set_knobs(monkeypatch, timeout_s=2.0)
    client = FakeClient({"memories": _entries(1)}, delay=0.2)
    provider = _provider(memori_byodb, client)

    assert len(provider.prefetch("anything").splitlines()) == 2


def test_raising_recall_fails_open(memori_byodb, monkeypatch):
    _set_knobs(monkeypatch)
    provider = _provider(
        memori_byodb, FakeClient(raise_exc=RuntimeError("sdk exploded"))
    )

    assert provider.prefetch("anything") == ""


@pytest.mark.parametrize("query", ["", "   ", "\n\t ", None])
def test_blank_query_returns_empty_and_recalls_nothing(memori_byodb, monkeypatch, query):
    _set_knobs(monkeypatch)
    client = FakeClient({"memories": _entries(3)})
    provider = _provider(memori_byodb, client)

    assert provider.prefetch(query) == ""
    assert client.calls == []  # attempted-not: the query gate precedes recall


def test_k_zero_disables_without_calling_recall(memori_byodb, monkeypatch):
    _set_knobs(monkeypatch, k=0)
    client = FakeClient({"memories": _entries(3)})
    provider = _provider(memori_byodb, client)

    assert provider.prefetch("anything") == ""
    assert client.calls == []


@pytest.mark.parametrize(
    "knobs",
    [{"k": 0}, {"max_chars": 0}, {"timeout_s": 0}, {"k": -1}],
    ids=["k0", "max_chars0", "timeout0", "k_negative"],
)
def test_any_zero_knob_disables(memori_byodb, monkeypatch, knobs):
    _set_knobs(monkeypatch, **knobs)
    client = FakeClient({"memories": _entries(3)})
    provider = _provider(memori_byodb, client)

    assert provider.prefetch("anything") == ""
    assert client.calls == []


def test_no_client_fails_open(memori_byodb, monkeypatch):
    """Uninitialized SDK (initialize() never ran) -> '', never raises."""
    _set_knobs(monkeypatch)
    provider = memori_byodb.MemoriBYODBMProvider()  # client=None

    assert provider.prefetch("anything") == ""


# ── knob parsing ────────────────────────────────────────────────────────────

def test_unparseable_knob_falls_back_to_default(memori_byodb, monkeypatch):
    _set_knobs(monkeypatch)
    monkeypatch.setenv("HSCC_MEMORI_PREFETCH_K", "not-a-number")
    client = FakeClient({"memories": _entries(10)})
    provider = _provider(memori_byodb, client)

    block = provider.prefetch("anything")

    # Junk K -> default K=5 applies (a 0/disable reading would have
    # returned '' and recalled nothing), so 5 entries are kept.
    assert len(block.splitlines()) == 1 + memori_byodb.PREFETCH_K_DEFAULT
    assert len(client.calls) == 1
