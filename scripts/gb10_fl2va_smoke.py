#!/usr/bin/env python3
"""Record a GB10 smoke test of the fl2va serving path (t_b7e5630b,
re-pointed at the LOCAL record store by t_56a587d0).

Fires the exact wire shape the fleet ships for a first+last keyframe job
(``videos.create`` with the start frame as the one multipart file part
``input_reference`` + ``extra_body={"task_type": "fl2va",
"last_frame_url": ...}`` — the shape t_048064f7 introduced), polls the job to
terminal, and ONLY on a real non-error completion appends a passing record to
the operator's ``~/.hscc/video_gen_fl2va_smoke.json`` (via
``hscc-bootstrap/fl2va_smoke.py``).

This is the USE-TIME unlock, not a rollout gate: the video_gen/openai_compat
provider refuses an fl2va request on a merely believed-capable model until a
passing record here names that model (or the operator grants the capability
in config.yaml). Nothing about this record blocks an install or a release —
the record lives LOCAL to the machine that ran the smoke, never in the repo,
and a stale/absent record costs exactly one refused call. Run this ON the
machine that can reach the serving model on a GB10 node, from wherever the
operator runs the fleet tooling (the record then unlocks THIS machine's
requests — the honest blast radius of one smoke).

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
import os
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "hscc-bootstrap"))
import fl2va_smoke  # noqa: E402  (sibling feature module: the record store)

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


def main(argv=None):
    ap = argparse.ArgumentParser(
        allow_abbrev=False,
        description="Run a real fl2va request against a GB10-served model and "
                    "record the pass locally, unlocking fl2va requests on "
                    "this machine.")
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
    ap.add_argument("--records", default=None,
                    help="records-file override (default: the "
                         "fl2va_smoke.RECORDS_FILE name under ~/.hscc)")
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

    # Only a REAL terminal pass records. A write failure propagates loudly
    # (exit != 0): a lost promise must not read as kept.
    record = fl2va_smoke.write_pass_record(
        ns.model, ns.gb10_node_label,
        notes=sanitize(ns.notes, ns.base_url),
        path=ns.records)
    path = ns.records or fl2va_smoke.default_records_path()
    print(f"GB10-SMOKE: PASS — {detail}; record written for "
          f"{record['model']} (gb10_node={record['gb10_node']}) to {path}")
    print("fl2va requests for this model are now allowed on THIS machine "
          "(the record is local by design — it is not committed anywhere)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
