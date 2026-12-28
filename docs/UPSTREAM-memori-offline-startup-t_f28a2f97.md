# Upstream issue text — memori: offline-start hazards (NOT POSTED, t_f28a2f97)

Text drafted 2026-12-28 for the memori maintainers. Deliberately not posted:
this repo is public and the issue belongs to the maintainer's timing.

---

**Title:** Embedder construction hangs forever without network — and re-requests
a file that does not exist in the model repo, while holding the GIL

**Environment:** memori 3.3.6, macOS arm64, embedded as a plugin host process
(a Hermes Agent memory provider). Model `Qdrant/all-MiniLM-L6-v2-onnx`
through vendored fastembed.

## What happens

1. **A missing file that can never be downloaded.** `EngineHandle.__new__`
   builds the embedder, which requests
   `https://huggingface.co/Qdrant/all-MiniLM-L6-v2-onnx/resolve/main/sentence_bert_config.json`.
   That repo does not contain the file — so the response can never be
   cached, and **every process start repeats the request, forever**.
   We worked around it by writing the file into the fastembed snapshot
   folder ourselves (`{"max_seq_length": 512, "do_lower_case": false}`);
   with it present the start takes 0.1 s and issues no request.

2. **No connect timeout, GIL held.** When huggingface.co is unreachable
   (our host lost routing for ~35 minutes), the connect does not fail —
   it blocks for minutes, and the request appears to hold the **Python
   lock**: the entire host process freezes, including threads unrelated
   to memori. Our watchdog killed every worker at 5 minutes, exit 130,
   zero model calls, with "Session turn lease refresh stayed locked
   through its lifetime" — the database was NOT locked.

3. **Per-call revalidation even when fully cached.** Measured with a
   recording local endpoint: the first `embed_texts(...)` re-validates
   `resolve/main/model.onnx` (3 GETs) even when the complete model is
   present in `FASTEMBED_CACHE_DIR`. Same class of hazard: any connect
   that hangs is an embedder that hangs.

## What we ask for

* **Release the GIL around network I/O.** If the Rust side blocks, it must
  not do so while holding the interpreter lock — a frozen host process is
  strictly worse than a slow one.
* **Set a connect/read timeout on hub requests** (seconds, not minutes),
  and fail the model build with a clear error past it. A host embedding
  memories can survive "model unavailable"; it cannot survive a frozen
  interpreter.
* **Do not re-request a file the repo does not have.** Resolve the file
  list once (or catch the 404 and remember it for the snapshot revision)
  instead of asking per start. Better: ship `sentence_bert_config.json`
  in the model repo, since the loader clearly wants it.
* Consider an **offline/lazy mode**: `memori.Embeddings(allow_download=False)`
  that raises immediately when the cache is incomplete instead of
  touching the network. (That single knob is all our plugin actually
  needed to make it safe.)

## Repro sketch

Warm the cache, point `HF_ENDPOINT` at a TCP listener that accepts but
never answers, then build the embedder — the process freezes entirely
(sample it: the main thread parks in the connect under the GIL).
Replace the endpoint with a recording 404 server and watch
`sentence_bert_config.json` asked on every fresh process while
`model.onnx` is re-validated on the first `embed_texts`.

---

## What hscc shipped meanwhile (context for maintainers)

The consuming plugin now: writes the missing config file itself when the
snapshot is otherwise complete; refuses to construct the SDK at all unless
the model cache is complete (memory-off per session, one warning, host
keeps running); does the first download only in a time-limited bootstrap
step; and prints the cache posture as a doctor row. Every measure is
workaround-grade — each one disappears if memori gets a connect timeout
and stops re-asking for a file that can never arrive.
