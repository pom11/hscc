#!/usr/bin/env python3
"""Record a GB10 smoke test of the fl2va serving path (t_b7e5630b).

Fires the exact wire shape the fleet ships for a first+last keyframe job
(``videos.create`` with the start frame as the one multipart file part
``input_reference`` + ``extra_body={"task_type": "fl2va",
"last_frame_url": ...}`` — the shape t_048064f7 introduced), polls the job to
terminal, and ONLY on a real non-error completion appends a passing record to
``configs/video_gen_gb10_smoke.json`` for ``gb10_smoke_gate.py`` to honour.

This is the rollout unlock: ``hscc-bootstrap/install_payload.py`` refuses to
deploy the fl2va payload entry until a record here passes for the model with
the matching payload sha256. Run this ON the machine that can reach the
serving model on a GB10 node (the serving model runs on GB10; the client runs
wherever the operator runs it), then commit the record.

Address hygiene (repo is public): the base URL is used transiently and NEVER
written to the record; error text is scrubbed of it before printing. Records
carry the node LABEL you pass (--gb10-node-label), never a host.

Exit codes: 0 recorded a pass, 1 smoke failed (no record written),
2 usage error, 3 openai package missing (run under an interpreter that has
it — e.g. the hermes venv).
"""

import argparse
import base64
import datetime
import json
import os
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "hscc-bootstrap"))
import gb10_smoke_gate  # noqa: E402  (sibling gate module)

# 1x1 red PNG — a decodable start frame so the smoke needs no fixture file.
# Pass --start-image for a realistic frame (some servers reject 1x1 inputs).
TINY_START_FRAME = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGA"
    "hKmMIQAAAABJRU5ErkJggg==")

_OK = frozenset({"completed", "succeeded"})
_TERMINAL = frozenset({"completed", "succeeded", "failed", "error",
                       "cancelled", "canceled", "expired"})

DEFAULT_API_KEY_ENVS = ("HSCC_PROXY_API_KEY", "OPENAI_API_KEY")

# Public-repo address hygiene (address_guard CI): a record or log line may
# never carry a host. The base_url's own host becomes <endpoint>; any bare
# IPv4(:port) — an operator pasting the tailnet address into --notes —
# becomes <redacted-host>.
_BARE_IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?\b")


def sanitize(text, base_url):
    """Scrub the endpoint out of any string before it is printed or stored."""
    text = str(text)
    host = base_url.split("://", 1)[-1].strip("/") if base_url else ""
    if host and host in text:
        text = text.replace(host, "<endpoint>")
    return _BARE_IPV4.sub("<redacted-host>", text)


def _api_key(envs):
    for name in envs:
        val = os.environ.get(name, "").strip()
        if val:
            return val, name
    return "", ""


def run_fl2va(base_url, api_key, model, start_bytes, end_image_url,
              timeout_s, poll_s=5.0, create_fn=None, retrieve_fn=None):
    """Execute one fl2va job; return (ok, detail). ``create_fn``/``retrieve_fn``
    are seams for tests; production uses the real openai SDK client so the
    smoke exercises exactly the client the fleet ships."""
    if create_fn is None:
        try:
            import openai
        except ImportError:
            print("openai package not importable — run this under an "
                  "interpreter that has it (e.g. ~/.hermes/hermes-agent/venv/"
                  "bin/python)", file=sys.stderr)
            raise SystemExit(3)
        client = openai.OpenAI(api_key=api_key, base_url=base_url)

        def create_fn(**kw):
            return client.videos.create(**kw)

        def retrieve_fn(job_id):
            return client.videos.retrieve(job_id)

    try:
        job = create_fn(
            model=model,
            prompt="GB10 fl2va rollout smoke",
            input_reference=start_bytes,
            extra_body={"task_type": "fl2va", "last_frame_url": end_image_url},
        )
        deadline = datetime.datetime.now(
            datetime.timezone.utc) + datetime.timedelta(seconds=timeout_s)
        while getattr(job, "status", None) not in _TERMINAL:
            if datetime.datetime.now(datetime.timezone.utc) > deadline:
                return False, (f"job {getattr(job, 'id', '?')} did not reach a "
                               f"terminal state within {timeout_s}s")
            import time
            time.sleep(poll_s)
            job = retrieve_fn(job.id)
    except Exception as exc:  # noqa: BLE001 — the smoke's whole point is honesty
        return False, f"{type(exc).__name__}: {exc}"
    status = getattr(job, "status", None)
    if status not in _OK:
        job_error = getattr(job, "error", None)
        return False, f"job ended status={status!r} error={job_error!r}"
    return True, f"job {getattr(job, 'id', '?')} status={status}"


def write_pass_record(repo_root, model, gb10_node, notes="",
                      records_path=None, base_url=""):
    """Append (replacing any prior record for the same model) a passing
    record pinned to the CURRENT payload sha. Returns the record dict."""
    sha = gb10_smoke_gate.payload_sha256(repo_root)
    path = (Path(records_path) if records_path
            else Path(repo_root) / gb10_smoke_gate.SMOKE_RECORDS_REL)
    records, _ = gb10_smoke_gate.load_records(repo_root, records_path=path)
    norm = gb10_smoke_gate._norm_model(model)
    kept = [r for r in records
            if gb10_smoke_gate._norm_model(r.get("model", "")) != norm]
    record = {
        "model": model,
        "status": "pass",
        "task_type": "fl2va",
        "gb10_node": gb10_node,
        "payload_sha256": sha,
        "recorded_at": datetime.datetime.now(
            datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if notes:
        record["notes"] = sanitize(notes, base_url)
    kept.append(record)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": gb10_smoke_gate.RECORDS_VERSION,
                                "smokes": kept}, indent=2) + "\n",
                    encoding="utf-8")
    return record


def main(argv=None):
    ap = argparse.ArgumentParser(
        allow_abbrev=False,
        description="Run a real fl2va request against a GB10-served model and "
                    "record the result for the rollout gate.")
    ap.add_argument("--base-url",
                    default=os.environ.get("HSCC_VIDEO_GEN_SMOKE_BASE_URL"),
                    help="OpenAI-compatible base URL of the live serving "
                         "model (env HSCC_VIDEO_GEN_SMOKE_BASE_URL); never "
                         "stored in the record")
    ap.add_argument("--model", required=True,
                    help="served model id, e.g. MiniMax-H3")
    ap.add_argument("--end-image-url", required=True,
                    help="http(s) URL of the end keyframe the SERVER can "
                         "fetch (the wire form fl2va takes for last_frame_url)")
    ap.add_argument("--start-image", default=None,
                    help="local file for the start frame (default: a tiny "
                         "built-in PNG; a real frame is more representative)")
    ap.add_argument("--gb10-node-label", required=True,
                    help="label of the GB10 node serving the model (e.g. "
                         "dgx-spark-2) — a name, never a host/URL")
    ap.add_argument("--api-key-env", default=None,
                    help=f"env var holding the bearer key (default order: "
                         f"{' > '.join(DEFAULT_API_KEY_ENVS)})")
    ap.add_argument("--timeout", type=int, default=900,
                    help="seconds to wait for the job (default 900)")
    ap.add_argument("--repo-root", default=str(REPO_ROOT),
                    help="repo whose configs/ registry is updated (default: "
                         "this checkout)")
    ap.add_argument("--records", default=None,
                    help="records file override (default: configs/"
                         "video_gen_gb10_smoke.json)")
    ap.add_argument("--notes", default="", help="free text for the record")
    ns = ap.parse_args(argv)

    if not ns.base_url:
        print("--base-url (or HSCC_VIDEO_GEN_SMOKE_BASE_URL) is required",
              file=sys.stderr)
        return 2
    if not ns.end_image_url.startswith(("http://", "https://")):
        print("--end-image-url must be an http(s) URL (the server fetches it)",
              file=sys.stderr)
        return 2
    if ns.api_key_env:
        envs = (ns.api_key_env,)
    else:
        envs = DEFAULT_API_KEY_ENVS
    key, key_src = _api_key(envs)
    if not key:
        print(f"no bearer key: set one of {'/'.join(envs)}", file=sys.stderr)
        return 2

    if ns.start_image:
        try:
            start_bytes = Path(ns.start_image).read_bytes()
        except OSError as exc:
            print(f"--start-image unreadable: {sanitize(exc, ns.base_url)}",
                  file=sys.stderr)
            return 2
    else:
        print("note: using the built-in 1x1 start frame; pass --start-image "
              "for a realistic first keyframe", file=sys.stderr)
        start_bytes = TINY_START_FRAME

    ok, detail = run_fl2va(ns.base_url, key, ns.model, start_bytes,
                           ns.end_image_url, ns.timeout)
    detail = sanitize(detail, ns.base_url)
    if not ok:
        print(f"GB10-SMOKE: FAIL — {detail}", file=sys.stderr)
        return 1

    record = write_pass_record(ns.repo_root, ns.model, ns.gb10_node_label,
                               notes=ns.notes, records_path=ns.records,
                               base_url=ns.base_url)
    print(f"GB10-SMOKE: PASS — {detail}; record written for "
          f"{record['model']} (payload_sha256={record['payload_sha256'][:12]}..., "
          f"gb10_node={record['gb10_node']}) to "
          f"{ns.records or gb10_smoke_gate.SMOKE_RECORDS_REL}")
    print("commit the record to unlock the rollout gate")
    return 0


if __name__ == "__main__":
    sys.exit(main())
