"""Doctor row: is the memori embedding-model cache COMPLETE for offline start?

One row, one answer (t_f28a2f97): can a worker load the embedding model
WITHOUT ever reaching huggingface.co? The incident it watches: memori
re-requests ``sentence_bert_config.json`` — a file the hub repo never had —
on every SDK build, so an unreachable hub freezes every worker at start
(exit 130 at ~5 min, 2026-12-28 09:02–09:36). A *half*-warm cache is the
same hazard class: the provider gate keeps memory OFF, workers start clean,
but nobody has any memory until a warm completes.

Verdicts (READ-ONLY throughout — a doctor row is a read, never a repair;
the repair belongs to the provider check / ``ensure_memori_sdk.py
--warm-model``):

* ``ok``     — every file a complete snapshot holds is present, including
  the locally-written ``sentence_bert_config.json``.
* ``warn`` (incident posture) — ONLY that file is missing: the next
  provider start repairs it in place; named so the operator sees WHY
  workers logged "memory OFF" before then.
* ``not ok`` — no snapshot, or model files missing: memory is OFF for
  every worker until ``ensure_memori_sdk.py --warm-model`` succeeds.
* ``not ok`` — read fault: named UNCHECKED, never a silent OK.

Constants MIRROR ``memori_byodb/_cache_env.py`` (deployed plugins are not
importable from bootstrap); the drift pin lives in
tests/test_doctor_memori_model.py (AST literal comparison, no import).

Inside a pytest process an uninjected call returns :func:`refused` — the
suite passes ``root=``/``cache_dir=`` at a fixture tree instead of reading
the operator's ``~/.cache``.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional

CHECK_NAME = "memori model cache (offline-start complete)"

# ── mirrored from memori_byodb/_cache_env.py (drift-pinned by test) ────────
FASTEMBED_CACHE_DIR_ENV = "FASTEMBED_CACHE_DIR"
MODEL_CACHE_DIRNAME = "models--Qdrant--all-MiniLM-L6-v2-onnx"
SNAPSHOT_FILES = (
    "config.json",
    "model.onnx",
    "special_tokens_map.json",
    "tokenizer.json",
    "tokenizer_config.json",
)
SENTENCE_BERT_NAME = "sentence_bert_config.json"

_WARM_FIX = ("run hscc-bootstrap/ensure_memori_sdk.py --warm-model (fetches "
             "the model once, outside any worker; workers never download)")


def _shared_cache_dir(env_get) -> Path:
    explicit = (env_get(FASTEMBED_CACHE_DIR_ENV) or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    return Path.home() / ".cache" / "fastembed"


def _pick_snapshot(cache_dir: Path) -> Optional[Path]:
    """Mirror of ``_cache_env.pick_snapshot`` (refs/main, else newest)."""
    base = cache_dir / MODEL_CACHE_DIRNAME / "snapshots"
    try:
        revisions = [p for p in base.iterdir() if p.is_dir()]
    except OSError:
        return None
    if not revisions:
        return None
    try:
        rev = (cache_dir / MODEL_CACHE_DIRNAME / "refs"
               / "main").read_text(encoding="utf-8").strip()
    except OSError:
        rev = ""
    if rev and (base / rev).is_dir():
        return base / rev
    try:
        return max(revisions, key=lambda p: p.stat().st_mtime)
    except OSError:
        return None


def refused() -> dict:
    return {"name": CHECK_NAME, "ok": False, "fatal": False,
            "detail": "memori model-cache row refused inside a pytest "
                      "process — its default input is the operator's real "
                      "~/.cache/fastembed; inject via run_doctor("
                      "_memori_model_cache_check=lambda: {...}) or call "
                      "doctor_check(root/cache_dir=<tmp fixture>)",
            "fix": "Tests build a tmp fastembed cache tree and pass "
                   "cache_dir=."}


def doctor_check(cache_dir: Optional[str] = None, *,
                 root: Optional[str] = None,
                 env: Optional[dict] = None) -> dict:
    """The row's verdict. Never raises. Reads only ``FASTEMBED_CACHE_DIR``
    and the cache tree under it — nothing else, and nothing is written."""
    if cache_dir is None and root is None and "pytest" in sys.modules:
        return refused()
    env_get = (env or {}).get if env is not None else _environ_get
    cache = (Path(cache_dir or root).expanduser()
             if (cache_dir or root) else _shared_cache_dir(env_get))
    name = {"name": CHECK_NAME, "ok": False, "fatal": False,
            "detail": "", "fix": ""}
    try:
        snapshot = _pick_snapshot(cache)
        if snapshot is None:
            name["detail"] = (f"no model snapshot under "
                              f"{cache / MODEL_CACHE_DIRNAME / 'snapshots'} "
                              f"— memory is OFF for every worker")
            name["fix"] = _WARM_FIX
            return name
        missing = [f for f in (*SNAPSHOT_FILES, SENTENCE_BERT_NAME)
                   if not (snapshot / f).exists()]
        if not missing:
            name["ok"] = True
            name["detail"] = (f"complete — snapshot {snapshot.name} in "
                              f"{cache} (offline start covered)")
            return name
        if missing == [SENTENCE_BERT_NAME]:
            name["detail"] = (
                f"snapshot {snapshot.name} lacks "
                f"{SENTENCE_BERT_NAME} — the provider repair writes it at "
                "the next provider start; until then workers log "
                "'Memori BYODB is OFF for this session'")
            name["fix"] = ("nothing to fetch — the file is not on the hub "
                           "and cannot be downloaded; it is written locally "
                           "with max_seq_length=512 (t_f28a2f97)")
            return name
        name["detail"] = (f"snapshot {snapshot.name} is missing "
                          + ", ".join(missing)
                          + " — memory is OFF for every worker")
        name["fix"] = _WARM_FIX
        return name
    except OSError as exc:
        name["detail"] = (f"model cache UNCHECKED: {type(exc).__name__}: "
                          f"{exc}")
        name["fix"] = "make the shared fastembed cache readable"
        return name


def _environ_get(key: str) -> str:
    import os
    return os.environ.get(key, "")
