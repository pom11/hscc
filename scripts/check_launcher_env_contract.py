#!/usr/bin/env python3
"""Launcher env-contract check against a pristine hermes-agent checkout.

Proves, per sanctioned seam, that the vars the HSCC launcher's gateway
``EnvironmentVariables`` block hands hermes (see
``hscc-bootstrap/ensure_gateway_plist.py``: the two concurrency caps, the
memori-augment pair, ``HERMES_HOME``, ``VIRTUAL_ENV``), plus host plumbing
(``HOME``/``PATH``/``PYTHONPATH``), still arrive at every child hermes builds.

Each seam calls the checkout's REAL env-builder chain with a synthetic
launch env and asserts a pinned arrival set. The law was established by
proving v1.0.8 and v1.1.0 byte-identical on every builder
(``build_subprocess_env``, ``served_profile_child_env``,
``strip_launch_profile_env``, ``apply_subprocess_home_env``,
``anchor_pythonpath``, ``pin_hermes_tree_on_pythonpath``, and
``hermes_cli/kanban_worker_env.py`` whole-file) — a new hermes version
that changes one arrival name fails here with that name in the message.

Pinned gap (by design, unchanged v1.0.8 -> v1.1.0): the dispatcher's
``worker_client_env`` seam is an allowlist (host plumbing +
``HERMES_*`` exact names), so the four ``HSCC_*`` names do NOT reach a
ROUTED dispatch's cold-started assignee gateway. It is asserted MISSING
on purpose: if a future hermes starts passing them, the check fails and
the pin gets revisited; if it stops passing an allowlisted name, it also
fails. Workers on an already-running gateway inherit the gateway's own
(plist-backed) environment and see the full block either way.

Run with the five imports the chain needs:
    uv run --with pydantic --with ruamel.yaml --with python-dotenv \
       --with rich --with pyyaml \
       python3 scripts/check_launcher_env_contract.py <hermes-checkout>

Exit 0 = every seam matches its pin. Exit 1 = a seam deviated (named on
stderr). Never writes anything.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

# Synthetic launch env: the plist block + the plumbing a launchd job keeps.
# Values are fixtures, never real endpoints.
def launch_env() -> dict[str, str]:
    home = str(Path.home())
    return {
        "HSCC_MAX_IN_PROGRESS": "10",
        "HSCC_MAX_IN_PROGRESS_PER_PROFILE": "3",
        "HSCC_MEMORI_AUGMENT_URL": "http://127.0.0.1:1/v1",
        "HSCC_MEMORI_AUGMENT_MODEL": "fixture-model",
        "HERMES_HOME": str(Path(home) / ".hermes"),
        "HERMES_REAL_HOME": home,
        "VIRTUAL_ENV": str(Path(home) / ".hermes/hermes-agent/venv"),
        "PATH": os.environ["PATH"],
        "HOME": home,
        "PYTHONPATH": str(Path(home) / ".hermes/plugins"),
    }


ALL = sorted(launch_env())
NO_VENV = [n for n in ALL if n != "VIRTUAL_ENV"]
# worker_client_env's allowlist keeps host plumbing + HERMES_* location
# names only; the HSCC_* block is the pinned loss.
WORKER_CLIENT_KEEPS = ["HERMES_HOME", "HERMES_REAL_HOME", "HOME", "PATH", "PYTHONPATH", "VIRTUAL_ENV"]
WORKER_CLIENT_DROPS = [
    "HSCC_MAX_IN_PROGRESS", "HSCC_MAX_IN_PROGRESS_PER_PROFILE",
    "HSCC_MEMORI_AUGMENT_MODEL", "HSCC_MEMORI_AUGMENT_URL",
]

PROBE = r"""
import json, os, sys
from pathlib import Path
root, payload = sys.argv[1], json.loads(sys.argv[2])
sys.path.insert(0, root)
os.environ["HERMES_REAL_HOME"] = payload["HERMES_REAL_HOME"]
from terminal_backends.local import (build_subprocess_env, strip_launch_profile_env)
from hermes_cli.kanban_worker_env import worker_client_env
from cron.scheduler_worker_env import anchor_pythonpath, pin_hermes_tree_on_pythonpath
from hermes_constants import apply_subprocess_home_env

def subset(env):
    return sorted(k for k in payload if k in env)

base = dict(payload)
strip_launch_profile_env(base, None)
wc = worker_client_env(dict(payload), Path(payload["HERMES_HOME"]) / "profiles" / "probe")
pp = anchor_pythonpath(pin_hermes_tree_on_pythonpath(dict(payload), Path(root)))
hc = dict(payload)
apply_subprocess_home_env(hc)
print(json.dumps({
    "build_scrub": subset(build_subprocess_env(base=dict(payload), scrub_secrets=True)),
    "build_noscrub": subset(build_subprocess_env(base=dict(payload), scrub_secrets=False)),
    "strip_launch_profile": subset(base),
    "worker_client": subset(wc),
    "pythonpath_anchor": subset(pp),
    "pythonpath_head": pp.get("PYTHONPATH", "").split(os.pathsep)[0],
    "pythonpath_keeps_plugins": str(payload["PYTHONPATH"]) in (pp.get("PYTHONPATH") or "").split(os.pathsep),
    "home_contract": subset(hc),
    "HOME_value": hc.get("HOME"),
}))
"""


def expected_seams(checkout: str, env: dict[str, str]) -> dict:
    return {
        "build_scrub": NO_VENV,   # supervised-process identity (VIRTUAL_ENV) is stripped by contract
        "build_noscrub": ALL,
        "strip_launch_profile": ALL,
        "worker_client": WORKER_CLIENT_KEEPS,
        "pythonpath_anchor": ALL,
        "home_contract": ALL,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("checkout", help="path to a pristine hermes-agent checkout")
    args = ap.parse_args()
    checkout = str(Path(args.checkout).resolve())
    if not (Path(checkout) / "terminal_backends" / "local.py").is_file():
        print(f"not a hermes-agent checkout: {checkout}", file=sys.stderr)
        return 2

    proc = subprocess.run(
        [sys.executable, "-c", PROBE, checkout,
         __import__("json").dumps(launch_env())],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        print("probe import failed — run this script via the documented "
              "uv command:\n" + proc.stderr, file=sys.stderr)
        return 2
    import json
    got = json.loads(proc.stdout)

    fails: list[str] = []
    for seam, want in expected_seams(checkout, launch_env()).items():
        arrived = got.get(seam, [])
        missing = sorted(set(want) - set(arrived))
        extra = sorted(set(arrived) - set(want))
        if missing or extra:
            fails.append(f"{seam}: missing={missing or '-'} unexpected={extra or '-'}")
        else:
            print(f"PASS  {seam}  ({len(arrived)} names as pinned)")

    # The pinned gap itself: HSCC_* must be exactly absent from worker_client.
    leaked = sorted(set(got.get("worker_client", [])) & set(WORKER_CLIENT_DROPS))
    if leaked:
        fails.append(f"worker_client: pinned-gap names now arrive {leaked} — "
                     "revisit the pin")
    else:
        print("PASS  worker_client pinned gap  (HSCC_* absent, as designed)")

    # PYTHONPATH to the hermes tree is pinned first; an existing plugins entry survives.
    if got.get("pythonpath_head") != checkout:
        fails.append(f"pythonpath_anchor: tree not pinned first ({got.get('pythonpath_head')!r})")
    elif not got.get("pythonpath_keeps_plugins"):
        fails.append("pythonpath_anchor: pre-existing PYTHONPATH entry was lost")
    else:
        print("PASS  PYTHONPATH pin  (tree first, pre-existing entries kept)")

    if fails:
        for f in fails:
            print(f"FAIL  {f}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
