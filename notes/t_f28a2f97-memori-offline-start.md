# t_f28a2f97 — MEMORI: a worker must start without the internet

Branch `wt/t_f28a2f97`. Deliverable tracker for this card (append findings as they land).

## Incident
09:02–09:36, every worker died ~5 min after start, exit 130, zero model calls;
"Session turn lease refresh stayed locked through its lifetime". DB not locked.
Root cause (reviewer-measured): memori 3.3.6 builds its embedder in
`EngineHandle.__new__`, which asks huggingface.co for
`sentence_bert_config.json` of `Qdrant/all-MiniLM-L6-v2-onnx`. The repo does
NOT have that file, so it is never cached and every start asks again. With the
hub unreachable the connect hangs for minutes and the library holds the Python
lock — the whole process stands still.

Host fix already applied by hand (28 Dec 09:37): the file
`{"max_seq_length": 512, "do_lower_case": false}` in
`~/.cache/fastembed/models--Qdrant--all-MiniLM-L6-v2-onnx/snapshots/<rev>/`.
Start → 0.1 s, no request. 512 reproduces stored vectors (cosine 1.0 on 7
rows); 256 does not (0.75 on long texts).

## Plan (card DoD → code)
1. `_cache_env.py` — atomic repair of the missing file (512), never overwrite,
   fail-open. + completeness check (`model_cache_status`).
2. Empty cache: never download in a worker's turn path.
   - bootstrap: `ensure_memori_sdk.warm_model_cache()` — one time-limited
     subprocess fetch with the env's own interpreter, clear warning on fail.
   - plugin: `initialize()` checks the cache; incomplete ⇒ memory OFF for the
     session, ONE warning, no client, worker goes on (never reaches SDK).
3. Tests: separate-process fake hub. Warm cache + recording hub → 0 requests.
   Blackhole hub (listen, never accept) + cold cache → start unblocked ≤10 s.
4. `hscc doctor`: one new row — memori model cache complete or not
   (`hscc-bootstrap/doctor_memori_model.py`, registry-wired).
5. Upstream issue text (text only, do not post):
   `docs/UPSTREAM-memori-offline-startup-t_f28a2f97.md`.
+ changelog.d fragment, DRAFT PR.

## Slice log
(none yet)
