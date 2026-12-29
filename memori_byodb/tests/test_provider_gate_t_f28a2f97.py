"""The offline-start gate on ``initialize()`` (t_f28a2f97).

The provider may not reach the memori SDK when the shared model cache is
incomplete: SDK construction re-requests a file the hub does not have and,
without network, hangs for minutes holding the Python lock (the 2026-12-28
09:02–09:36 worker deaths). ``initialize`` therefore consults
``_cache_env.model_cache_status`` before constructing the client and, when
not ready, leaves memory OFF for the session with ONE warning — the worker
goes on.

The client class is STUBBED for the gate-opens test: a fake snapshot is not
a loadable ONNX model, so driving the real SDK here would fail for a reason
unrelated to the gate; what "the door opened" means in-process is exactly
that client construction was reached. The real end-to-end (genuine cache,
real embedder, separate hub process) is ``test_offline_hub.py``.

Imports the provider the way Hermes does — a one-symlink shim dir on
``sys.path``, repo root deliberately absent (see tests/conftest.py).
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import pytest

import _cache_env

REPO_ROOT = Path(_cache_env.__file__).resolve().parents[1]

REV = "c" * 40


@pytest.fixture(scope="module")
def memori_byodb(tmp_path_factory):
    """``memori_byodb`` imported through a one-symlink shim (runtime shape)."""
    shim = tmp_path_factory.mktemp("provider-shim")
    link = shim / "memori_byodb"
    if not link.exists():
        link.symlink_to(REPO_ROOT / "memori_byodb", target_is_directory=True)
    sys.path.insert(0, str(shim))
    try:
        import memori_byodb as mod
    finally:
        sys.path.remove(str(shim))
    return mod


@pytest.fixture()
def session_home(tmp_path, monkeypatch, memori_byodb):
    """A tmp hermes home with a memori config, shared cache pointed at an
    EMPTY tmp fastembed dir. Returns (hermes_home, cache_dir).

    ``_DEFAULT_HOME`` — the module-import snapshot of ``~/.hermes`` — is
    sealed to a non-existent path: the provider's config fallback would
    otherwise find the OPERATOR's real ``memori_byodb.json`` and every
    not-configured assertion below would read someone's live state.
    """
    home = tmp_path / "home"
    home.mkdir()
    cache = tmp_path / "fastembed"
    monkeypatch.setenv("FASTEMBED_CACHE_DIR", str(cache))
    monkeypatch.setattr(memori_byodb, "_DEFAULT_HOME", home / "no-default")
    (home / "memori_byodb.json").write_text(json.dumps({
        "entityId": "t-f28a2f97", "projectId": "gate",
        "dbPath": str(home / "memori.db"),
    }), encoding="utf-8")
    return home, cache


def _seed_complete(cache: Path) -> Path:
    """A COMPLETE fake snapshot (regular files; no real SDK loads them —
    the client class is stubbed wherever construction would be reached)."""
    snap = _cache_env.model_snapshots_dir(cache) / REV
    snap.mkdir(parents=True, exist_ok=True)
    for name in _cache_env.SNAPSHOT_FILES:
        (snap / name).write_text(f"content of {name}\n", encoding="utf-8")
    (snap / _cache_env.SENTENCE_BERT_FILENAME).write_text(
        _cache_env.SENTENCE_BERT_CONFIG_TEXT, encoding="utf-8")
    return snap


# ── cold cache: memory OFF, worker goes on ─────────────────────────────────


def test_cold_cache_initializes_without_client_and_warns_once(
        memori_byodb, session_home, caplog):
    home, _cache = session_home
    provider = memori_byodb.MemoriBYODBMProvider()

    with caplog.at_level(logging.WARNING):
        provider.initialize("sess-1", hermes_home=str(home))  # must not raise

    assert provider._client is None
    assert "no snapshot" in provider._memory_off_reason
    warnings = [r for r in caplog.records if "OFF for this session" in r.message]
    assert len(warnings) == 1, "exactly ONE warning — not one per turn"
    text = warnings[0].getMessage()
    assert "--warm-model" in text, "the warning names the way back to memory"
    assert "t_f28a2f97" in text


def test_cold_cache_every_turn_path_stays_silent_safe(memori_byodb,
                                                     session_home):
    """The fail-open contracts downstream of the gate: prefetch yields "",
    sync_turn returns, tool calls answer with the named error — nothing
    raises into a turn."""
    home, _cache = session_home
    provider = memori_byodb.MemoriBYODBMProvider()
    provider.initialize("sess-2", hermes_home=str(home))

    assert provider.prefetch("anything") == ""
    provider.sync_turn("u", "a")            # no thread started, no raise
    answer = json.loads(provider.handle_tool_call(
        "memori_byodb_recall", {"query": "x"}))
    assert "OFF" in answer["error"]
    assert "no snapshot" in answer["error"]


def test_missing_config_still_raises(memori_byodb, tmp_path, monkeypatch):
    """The pre-existing contract (no config ⇒ RuntimeError) is NOT softened:
    the gate is about the MODEL, not the config."""
    monkeypatch.setenv("FASTEMBED_CACHE_DIR", str(tmp_path / "fc"))
    monkeypatch.setattr(memori_byodb, "_DEFAULT_HOME",
                        tmp_path / "no-default-home")
    empty_home = tmp_path / "no-config"
    empty_home.mkdir()
    monkeypatch.chdir(empty_home)  # keep any stray relative write in the tmp
    provider = memori_byodb.MemoriBYODBMProvider()
    with pytest.raises(RuntimeError, match="not configured"):
        provider.initialize("s", hermes_home=str(empty_home))


# ── ready cache: the gate opens ────────────────────────────────────────────


def test_ready_cache_builds_the_client(memori_byodb, session_home,
                                       monkeypatch):
    home, cache = session_home
    _seed_complete(cache)
    built = {}

    def _stub_client(**kwargs):
        built.update(kwargs)
        return object()

    monkeypatch.setattr(memori_byodb, "MemoriBYODBClient", _stub_client)
    provider = memori_byodb.MemoriBYODBMProvider()
    provider.initialize("sess-3", hermes_home=str(home))

    assert provider._client is not None
    assert built["entity_id"] == "t-f28a2f97"
    assert provider._memory_off_reason == ""


def test_incident_posture_repairs_then_builds(memori_byodb, session_home,
                                              monkeypatch):
    """Five files, no sentence_bert_config.json — the 09:02 posture. The
    gate's status check REPAIRS it and the session keeps its memory."""
    home, cache = session_home
    snap = _seed_complete(cache)
    (snap / _cache_env.SENTENCE_BERT_FILENAME).unlink()

    monkeypatch.setattr(
        memori_byodb, "MemoriBYODBClient", lambda **kw: object())
    provider = memori_byodb.MemoriBYODBMProvider()
    provider.initialize("sess-4", hermes_home=str(home))

    assert provider._client is not None
    assert (snap / _cache_env.SENTENCE_BERT_FILENAME).is_file()


def test_caller_passed_client_bypasses_the_gate(memori_byodb, session_home):
    """A caller that hands in a client has already decided about the SDK —
    the gate guards OUR construction, not an injected test double."""
    home, _cache = session_home
    sentinel = object()
    provider = memori_byodb.MemoriBYODBMProvider(client=sentinel)
    provider.initialize("sess-5", hermes_home=str(home))
    assert provider._client is sentinel


# ── the wiring order, as text ──────────────────────────────────────────────


def test_gate_precedes_client_construction():
    """Behavioural tests cannot see this order (a cold-cache initialize
    returns long before construction either way), so pin the source: the
    status check must sit above the only ``MemoriBYODBClient(` construction
    in ``initialize``."""
    src = (REPO_ROOT / "memori_byodb" / "__init__.py").read_text()
    gate = src.index("status = model_cache_status()")
    build = src.index("MemoriBYODBClient(\n")
    assert gate < build
