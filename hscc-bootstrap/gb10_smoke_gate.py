"""GB10 smoke gate for the video_gen/openai_compat fl2va payload (t_b7e5630b).

Deployment gate, fail-closed: the fleet rollout (``install_payload.py``, and
through it every ``bootstrap.sh`` pass) must NOT ship the fl2va code path —
``end_image_url`` mapped to ``task_type=fl2va`` + ``last_frame_url`` — until a
GB10 smoke test has been recorded as passing for every serving model the
payload source hard-codes as fl2va-capable.

Why a gate: the fl2va mapping is only believed by server docs, not proven
against a live server, until someone fires a real first+last keyframe request
at a model served on a GB10 node (MiniMax-H3 today). A fleet rollout of an
unproven fl2va line ships a wire-format guess to every worker; the smoke is
the one artifact that turns "the docs say so" into "we watched it work".

Mechanics:
- ``fl2va_models()`` reads the payload source's ``_MODEL_CAPS`` table with
  ``ast`` (no import of the plugin — its module-level deps are runtime-only).
- A passing record lives in ``configs/video_gen_gb10_smoke.json`` (committed);
  ``scripts/gb10_fl2va_smoke.py`` writes it after a real request succeeds.
- A record only counts when it names the model, has ``status == "pass"``,
  a non-empty ``gb10_node`` label, and its ``payload_sha256`` equals the
  sha256 of the payload ``__init__.py`` being shipped — editing the fl2va code
  path invalidates old smokes, exactly as a rollout should require.
- Anything missing, unreadable, malformed, or unparsable is a BLOCK. The
  gate has no bypass flag on purpose; the only unlock is a recorded pass.

Address hygiene (repo is public): records carry a node LABEL, never a host or
URL. Nothing here reads or stores endpoints.
"""

import ast
import hashlib
import json
import re
from pathlib import Path

#: The payload entry this gate watches. Gating is keyed on the entry name so
#: a rollout that does not request it (any other payload) is untouched.
FL2VA_PAYLOAD_ENTRY = "install/hscc-plugins/video_gen/openai_compat"

#: Committed registry of smoke results, relative to the repo root.
SMOKE_RECORDS_REL = "configs/video_gen_gb10_smoke.json"

#: Schema version of the records file (writer and reader agree on this).
RECORDS_VERSION = 1

GATE_TAG = "GB10-SMOKE-GATE"


def _init_py(repo_root):
    return Path(repo_root) / FL2VA_PAYLOAD_ENTRY / "__init__.py"


def payload_sha256(repo_root):
    """sha256 of the payload entry's ``__init__.py`` (what a smoke pins)."""
    p = _init_py(repo_root)
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest()
    except OSError:
        return ""


def _norm_model(model):
    return re.sub(r"[^a-z0-9]", "", str(model).lower())


def fl2va_models(repo_root):
    """Model ids the payload source declares ``supports_fl2va=True`` for.

    Returns a sorted list (possibly empty = no fl2va line = gate inert), or
    ``None`` when the file exists but the ``_MODEL_CAPS`` table cannot be
    parsed — the caller MUST treat ``None`` as a block (we cannot prove the
    payload fl2va-free).
    """
    p = _init_py(repo_root)
    try:
        tree = ast.parse(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, SyntaxError, UnicodeDecodeError):
        return None
    for node in tree.body:
        # The shipped source writes an ANNOTATED assignment
        # (``_MODEL_CAPS: Dict[str, Dict[str, Any]] = {...}`` → ast.AnnAssign).
        # Accept both shapes: matching bare ast.Assign only was the exact
        # mistake this gate exists to prevent — the tests passed on a
        # plain-assign fixture while the real annotated table read as absent.
        value = None
        if isinstance(node, ast.Assign):
            names = [t for t in node.targets if isinstance(t, ast.Name)]
            if len(names) == 1 and names[0].id == "_MODEL_CAPS":
                value = node.value
        elif (isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
              and node.target.id == "_MODEL_CAPS" and node.value is not None):
            value = node.value
        if value is None:
            continue
        try:
            table = ast.literal_eval(value)
        except (ValueError, SyntaxError):
            return None
        if not isinstance(table, dict):
            return None
        out = []
        for model_id, caps in table.items():
            if isinstance(caps, dict) and caps.get("supports_fl2va"):
                out.append(str(model_id))
        return sorted(out)
    # No _MODEL_CAPS assignment at all: the source predates per-model caps,
    # so it cannot carry an fl2va row. Inert.
    return []


def load_records(repo_root, records_path=None):
    """Return ``(records, error)`` — ``records`` is a list of dicts, ``error``
    a human-readable string when the registry is missing/malformed."""
    path = (Path(records_path) if records_path
            else Path(repo_root) / SMOKE_RECORDS_REL)
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [], (f"no smoke records file at {path.name} "
                    f"(expected at {SMOKE_RECORDS_REL}) — a passing GB10 smoke "
                    "must be recorded and committed before rollout")
    except (OSError, json.JSONDecodeError) as exc:
        return [], f"smoke records file unreadable or malformed: {exc}"
    if not isinstance(doc, dict) or not isinstance(doc.get("smokes"), list):
        return [], (f'smoke records file malformed: expected an object with '
                    f'a "smokes" list')
    return [r for r in doc["smokes"] if isinstance(r, dict)], ""


def gate_decision(repo_root, records_path=None):
    """Evaluate the gate for the current payload. Returns
    ``{"required": [...], "ok": bool, "reasons": [...]}``; ``reasons`` is
    non-empty exactly when ``ok`` is False. Never raises for a bad input —
    every failure mode is a reason (fail closed).
    """
    models = fl2va_models(repo_root)
    if models is None:
        return {"required": [], "ok": False, "reasons": [
            f"{GATE_TAG}: payload source {_init_py(repo_root).name} exists but "
            "its _MODEL_CAPS table cannot be parsed — the gate cannot prove the "
            "payload is fl2va-free, so it fails closed. Fix the source (or "
            "record smokes for every fl2va-capable model) and re-run."]}
    if not models:
        return {"required": [], "ok": True, "reasons": []}

    records, err = load_records(repo_root, records_path=records_path)
    if err:
        return {"required": models, "ok": False, "reasons": [f"{GATE_TAG}: {err}"]}

    sha = payload_sha256(repo_root)
    reasons = []
    for model in models:
        matches = [r for r in records
                   if _norm_model(r.get("model", "")) == _norm_model(model)]
        if not matches:
            reasons.append(
                f"{GATE_TAG}: no GB10 smoke recorded for fl2va-capable model "
                f"{model!r} — run scripts/gb10_fl2va_smoke.py --model {model} "
                "against the live serving node and commit the record before "
                "this rollout may proceed")
            continue
        # Best of the matching records: a record passes only when status is
        # "pass", it names a gb10_node, and it pins the payload sha we ship.
        passed = [r for r in matches
                  if str(r.get("status", "")).lower() == "pass"]
        if not passed:
            reasons.append(
                f"{GATE_TAG}: GB10 smoke on record for {model!r} is not a pass "
                f"(status={matches[-1].get('status')!r}) — rollout stays blocked")
            continue
        fresh = [r for r in passed
                 if str(r.get("payload_sha256", "")) == sha]
        if not fresh:
            reasons.append(
                f"{GATE_TAG}: GB10 smoke for {model!r} was recorded against a "
                f"different payload (recorded sha256 "
                f"{str(passed[-1].get('payload_sha256'))[:12]!r}..., shipping "
                f"{sha[:12]!r}...) — the fl2va code path changed since the "
                "smoke; re-run scripts/gb10_fl2va_smoke.py")
            continue
        labeled = [r for r in fresh if str(r.get("gb10_node", "")).strip()]
        if not labeled:
            reasons.append(
                f"{GATE_TAG}: GB10 smoke for {model!r} does not name a "
                "gb10_node — the smoke must run against a serving model on a "
                "GB10 node, and the record must carry that node's label")
            continue
    return {"required": models, "ok": not reasons, "reasons": reasons}


def blocked_entries(repo_root, payload, records_path=None):
    """Map payload-entry name -> reasons list for entries this gate blocks.

    Empty dict when the requested payload contains no gated entry, or every
    gate is satisfied. Entries are matched exactly, so an unrelated payload
    never trips the gate.
    """
    blocked = {}
    for name in payload:
        if name == FL2VA_PAYLOAD_ENTRY:
            decision = gate_decision(repo_root, records_path=records_path)
            if not decision["ok"]:
                blocked[name] = decision["reasons"]
    return blocked


def main(argv=None):
    """Read-only CLI: print the decision, exit 0 pass / 1 blocked. Lets a
    rollout pipeline or CI job ask the same question bootstrap does."""
    import argparse
    import sys

    ap = argparse.ArgumentParser(
        allow_abbrev=False,
        description="Check the GB10 smoke gate for the video_gen/openai_compat "
                    "fl2va payload (read-only; exit 1 = rollout would block).")
    ap.add_argument("--repo-root", default=None,
                    help="repo to evaluate (default: this file's repo)")
    ap.add_argument("--records", default=None,
                    help=f"records file override (default: {SMOKE_RECORDS_REL})")
    ns = ap.parse_args(argv)
    repo_root = ns.repo_root or str(Path(__file__).resolve().parent.parent)
    decision = gate_decision(repo_root, records_path=ns.records)
    print(json.dumps(decision, indent=2))
    sys.exit(0 if decision["ok"] else 1)


if __name__ == "__main__":
    main()
