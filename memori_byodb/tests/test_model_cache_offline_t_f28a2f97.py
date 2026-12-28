"""A worker must start without the internet (t_f28a2f97).

memori 3.3.6 builds its embedder in ``EngineHandle.__new__`` and asks
huggingface.co for ``sentence_bert_config.json`` of
``Qdrant/all-MiniLM-L6-v2-onnx`` — a file the repo does not contain, so it is
never cached and every start asks again. With the hub unreachable the connect
hangs for minutes *while holding the Python lock*: 2026-12-28, 09:02–09:36,
every worker on this host died ~5 min after start (exit 130, zero model
calls, "Session turn lease refresh stayed locked through its lifetime").

What the tests below pin, in order:

  1. a complete snapshot is READY and nothing about it is rewritten;
  2. the incident posture (five files, no ``sentence_bert_config.json``)
     self-repairs to ready — the exact pinned content, atomically;
  3. an existing file is NEVER overwritten, not even one holding 256;
  4. no snapshot / incomplete snapshot ⇒ NOT ready, nothing written, the
     check names the gap (the download is bootstrap's job, never this one);
  5. a refused write fails open — no raise, no stray ``.tmp`` left behind;
  6. ``refs/main`` resolves the revision like the SDK's own reader does;
  7. a broken symlink is a missing file, not a present one;
  8. the check never raises, whatever the cache dir actually is.

Offline and hermetic throughout: every cache is a tmp dir built here, and
nothing in this file opens a socket. The with-a-real-hub legs are
``test_offline_hub.py`` next door (the library holds the Python lock, so a
fake hub must be a separate process).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

import _cache_env
from _cache_env import (
    MODEL_CACHE_DIRNAME,
    SENTENCE_BERT_CONFIG_TEXT,
    SENTENCE_BERT_FILENAME,
    SNAPSHOT_FILES,
)

REV = "d13954661f83248295ba75c1ed411eef3b7b936e"  # the revision on this host


def _snapshot(tmp_path: Path, rev: str = REV) -> Path:
    snap = _cache_env.model_snapshots_dir(tmp_path) / rev
    snap.mkdir(parents=True, exist_ok=True)
    return snap


def _seed(snap: Path, *, with_sentence: bool = True, skip: str = "") -> Path:
    """Materialise a finished download. Real downloads symlink the files
    into ``blobs/``; regular files exercise the same ``.exists()`` path."""
    blobs = snap.parents[2] / "models--Qdrant--all-MiniLM-L6-v2-onnx" / "blobs"
    blobs.mkdir(parents=True, exist_ok=True)
    for name in SNAPSHOT_FILES:
        if name == skip:
            continue
        blob = blobs / name
        blob.write_text(f"content of {name}\n", encoding="utf-8")
        (snap / name).symlink_to(os.path.relpath(blob, snap))
    if with_sentence:
        (snap / SENTENCE_BERT_FILENAME).write_text(
            SENTENCE_BERT_CONFIG_TEXT, encoding="utf-8")
    return snap


# ── 1. complete means ready, and complete means UNTOUCHED ──────────────────


def test_complete_cache_is_ready_and_untouched(tmp_path):
    snap = _seed(_snapshot(tmp_path))
    canary = (snap / SENTENCE_BERT_FILENAME).read_bytes()

    status = _cache_env.model_cache_status(tmp_path)

    assert status["ready"] is True, status
    assert status["missing"] == []
    assert status["repaired"] is False
    assert status["snapshot"] == str(snap)
    assert (snap / SENTENCE_BERT_FILENAME).read_bytes() == canary
    # Nothing else in the tree was created either.
    assert not list(snap.glob(".*"))


# ── 2. the incident posture repairs itself ─────────────────────────────────


def test_missing_sentence_config_is_repaired_to_ready(tmp_path):
    snap = _seed(_snapshot(tmp_path), with_sentence=False)

    status = _cache_env.model_cache_status(tmp_path)

    assert status["ready"] is True, status
    assert status["repaired"] is True
    target = snap / SENTENCE_BERT_FILENAME
    assert target.is_file()
    assert target.read_text(encoding="utf-8") == SENTENCE_BERT_CONFIG_TEXT
    # 512, not the tokenizer default 256: the stored vectors are 512-vectors
    # (cosine 1.0 on 7 rows at 512, 0.75 on long texts at 256 — card law).
    assert '"max_seq_length": 512' in SENTENCE_BERT_CONFIG_TEXT
    # Atomic write leaves no litter behind.
    assert not list(snap.glob(".*"))


def test_repair_is_idempotent(tmp_path):
    _seed(_snapshot(tmp_path), with_sentence=False)

    first = _cache_env.model_cache_status(tmp_path)
    second = _cache_env.model_cache_status(tmp_path)

    assert first["ready"] and second["ready"]
    assert first["repaired"] is True
    assert second["repaired"] is False  # second call finds nothing to do


# ── 3. never overwrite an existing file ────────────────────────────────────


def test_existing_file_never_overwritten_even_a_wrong_one(tmp_path):
    """A 256 file is WRONG (it silently re-vectors every stored row) — and
    still not ours to rewrite: it is someone's deliberate state, and the
    rule that keeps the repair honest is that it never overwrites, period."""
    snap = _seed(_snapshot(tmp_path))
    wrong = '{"max_seq_length": 256, "do_lower_case": false}\n'
    target = snap / SENTENCE_BERT_FILENAME
    target.write_text(wrong, encoding="utf-8")

    status = _cache_env.model_cache_status(tmp_path)

    assert status["ready"] is True
    assert status["repaired"] is False
    assert target.read_text(encoding="utf-8") == wrong


# ── 4. not-ready postures name the gap and write nothing ───────────────────


def test_no_snapshot_is_not_ready(tmp_path):
    status = _cache_env.model_cache_status(tmp_path)

    assert status["ready"] is False
    assert "no snapshot" in status["reason"]
    assert status["missing"] == [*SNAPSHOT_FILES, SENTENCE_BERT_FILENAME]
    assert not _cache_env.model_snapshots_dir(tmp_path).exists()


def test_incomplete_snapshot_is_not_ready_and_not_written(tmp_path):
    """Repair is reserved for the ONE file the hub can never supply. A
    half-downloaded model stays exactly as found — fetching it is
    bootstrap's job, never a turn-path side effect."""
    snap = _seed(_snapshot(tmp_path), with_sentence=False, skip="model.onnx")

    status = _cache_env.model_cache_status(tmp_path)

    assert status["ready"] is False
    assert status["repaired"] is False
    assert "model.onnx" in status["missing"]
    assert SENTENCE_BERT_FILENAME in status["missing"]
    assert not (snap / SENTENCE_BERT_FILENAME).exists()


# ── 5. a refused write fails open ──────────────────────────────────────────


def test_readonly_snapshot_fails_open(tmp_path):
    snap = _seed(_snapshot(tmp_path), with_sentence=False)
    os.chmod(snap, 0o500)
    try:
        status = _cache_env.model_cache_status(tmp_path)  # must not raise
    finally:
        os.chmod(snap, 0o700)

    assert status["ready"] is False
    assert status["repaired"] is False
    assert status["missing"] == [SENTENCE_BERT_FILENAME]
    assert not list(snap.glob(".*"))  # no .tmp survivor of the refused write


# ── 6. refs/main resolves like the SDK's own reader ────────────────────────


def test_refs_main_pins_the_revision(tmp_path):
    old = _seed(_snapshot(tmp_path, "a" * 40))
    newer = _snapshot(tmp_path, "b" * 40)  # newer mtime, EMPTY
    ref = (tmp_path / MODEL_CACHE_DIRNAME / "refs")
    ref.mkdir(parents=True, exist_ok=True)
    (ref / "main").write_text("a" * 40 + "\n", encoding="utf-8")

    status = _cache_env.model_cache_status(tmp_path)

    assert status["snapshot"] == str(old)  # refs/main wins over mtime
    assert status["ready"] is True


def test_broken_refs_main_falls_back_to_newest(tmp_path):
    _seed(_snapshot(tmp_path, "a" * 40))
    newer = _seed(_snapshot(tmp_path, "b" * 40))
    stamp = newer.stat().st_mtime + 10  # deterministic "newest", no mtime ties
    os.utime(newer, (stamp, stamp))
    ref = (tmp_path / MODEL_CACHE_DIRNAME / "refs")
    ref.mkdir(parents=True, exist_ok=True)
    (ref / "main").write_text("c" * 40, encoding="utf-8")  # no such snapshot

    status = _cache_env.model_cache_status(tmp_path)

    assert status["snapshot"] == str(newer)
    assert status["ready"] is True


# ── 7. a dangling symlink is a missing file ────────────────────────────────


def test_broken_symlink_counts_as_missing(tmp_path):
    snap = _seed(_snapshot(tmp_path))
    (snap / "model.onnx").unlink()
    (snap / "model.onnx").symlink_to("../../blobs/never-downloaded")

    status = _cache_env.model_cache_status(tmp_path)

    assert status["ready"] is False
    assert status["missing"] == ["model.onnx"]


# ── 8. the check never raises, whatever the input is ───────────────────────


@pytest.mark.parametrize("weird", ["file", "no-such-dir", "empty-file-dir"])
def test_status_never_raises_on_weird_cache_dirs(tmp_path, weird):
    if weird == "file":
        cache = tmp_path / "a-file"
        cache.write_text("not a cache dir\n")
    elif weird == "no-such-dir":
        cache = tmp_path / "no-such-dir"
    else:  # a regular file where the snapshots DIR should be
        cache = tmp_path / "half"
        (cache / MODEL_CACHE_DIRNAME).mkdir(parents=True)
        (cache / MODEL_CACHE_DIRNAME / "snapshots").write_text("nope\n")

    status = _cache_env.model_cache_status(cache)

    assert status["ready"] is False
    assert status["reason"]


# ── 9. two workers starting together both keep their memory ────────────────


def test_losing_the_repair_race_is_still_ready(tmp_path, monkeypatch):
    snap = _seed(_snapshot(tmp_path), with_sentence=False)

    def other_worker_wins(snapshot):
        (snapshot / SENTENCE_BERT_FILENAME).write_text(
            SENTENCE_BERT_CONFIG_TEXT, encoding="utf-8")
        return False  # what the real function answers for a file it finds

    monkeypatch.setattr(
        _cache_env, "repair_sentence_bert_config", other_worker_wins)

    status = _cache_env.model_cache_status(tmp_path)

    assert status["ready"] is True, status
    assert status["repaired"] is False
    assert status["snapshot"] == str(snap)
