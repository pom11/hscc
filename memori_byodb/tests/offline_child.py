"""Child for the offline-hub legs (t_f28a2f97) — run under a scrubbed env,
cwd a temp dir, one JSON per line on stdout. Never imported.

    python offline_child.py status            model_cache_status only
    python offline_child.py initialize <home>  provider.initialize end-to-end
                                               (the worker's start path)
    python offline_child.py embed              a REAL embed_texts call — the
                                               action that re-requests
                                               sentence_bert_config.json
"""

import json
import sys
import time

mode = sys.argv[1]

import memori_byodb  # noqa: E402  (shim dir on PYTHONPATH — runtime shape)

if mode == "status":
    t0 = time.monotonic()
    status = memori_byodb.model_cache_status()
    print(json.dumps({"phase": "status", "ready": status["ready"],
                      "repaired": status["repaired"],
                      "elapsed": time.monotonic() - t0}))
elif mode == "embed":
    from memori.embeddings import embed_texts
    t0 = time.monotonic()
    embed_texts(["offline hub probe"], model="all-MiniLM-L6-v2")
    print(json.dumps({"phase": "embed",
                      "elapsed": time.monotonic() - t0}))
elif mode == "initialize":
    provider = memori_byodb.MemoriBYODBMProvider()
    t0 = time.monotonic()
    provider.initialize("offline-child", hermes_home=sys.argv[2])
    print(json.dumps({"phase": "initialize",
                      "client_none": provider._client is None,
                      "reason": provider._memory_off_reason,
                      "elapsed": time.monotonic() - t0}))
else:
    raise SystemExit(f"unknown mode {mode!r}")
