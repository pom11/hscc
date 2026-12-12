"""Preserve the HSCC env block in the gateway's launchd plist (card t_499a6f0c).

The supervised gateway (``ai.hermes.gateway``) carries an hscc-owned
``EnvironmentVariables`` block that no other surface sets: it is how the
gateway process — and every worker it spawns — gets the dispatch caps and the
memori augmentation route. Measured this card, 2026-12-12, the live plist
carries HSCC_MAX_IN_PROGRESS / HSCC_MAX_IN_PROGRESS_PER_PROFILE /
HSCC_MEMORI_AUGMENT_MODEL / HSCC_MEMORI_AUGMENT_URL / VIRTUAL_ENV.

The 1.0.2-cutover post-mortem (docs/RELEASE-PLAN-hermes-1.0-deps.md §7e,
t_4b67a695) measured that Hermes 1.0.2's ``generate_launchd_plist()`` — the
thing behind ``hermes gateway start`` — would REPLACE this plist with an
osascript wrapper that DROPS the whole HSCC env block. The reviewer decided
the plist is NOT to be regenerated; the operator standing rule this module
enforces is: if anything ever does regenerate it, bootstrap re-asserts the
HSCC env block.

Fill-missing, never clobber (the house rule, e.g.
``enable_plugins.ensure_memory_provider_everywhere``): a value already
present is an operator statement and stays byte-identical — this module
repairs what a regeneration DROPPED, it never re-points a live service.
An absent plist is left absent: creating a LaunchAgent is the gateway
install's job, never a repair step's.

Fail closed on a plist we cannot read: an unreadable plist is an
environment fault, not proof the env block is missing — overwriting a plist
we never parsed, and reporting a green "re-asserted", would be the
t_a763020e class of bug (fail open on a read that only LOOKED empty).

Writes keep the house discipline: a timestamped backup via
backup_util.backup_file first, then an atomic tmp+os.replace, XML format
(the live plist's measured format). launchd keeps whatever it last
bootstrapped, so a real change reports ``reload_required`` — bootstrap
restarts the supervised gateway, which re-reads the plist; we never
bootout/bootstrap from here.

Best-effort by contract: nothing raises; the one-line JSON on stdout is
bootstrap.sh's captured report, errors go to stderr as ``[WARN]`` lines.
"""
import argparse
import json
import os
import plistlib
import sys

import backup_util

# The one launchd label hscc supervises (restart_daemon.sh owns the reload).
GATEWAY_LABEL = "ai.hermes.gateway"


def _gateway_plist_path():
    """The live gateway plist path, HOME-relative (never a literal path)."""
    return os.path.join(os.path.expanduser("~"), "Library",
                        "LaunchAgents", f"{GATEWAY_LABEL}.plist")


def _hermes_home_root():
    """Root Hermes home via backup_util's ladder (never a literal path)."""
    return backup_util._hermes_root(os.environ.get("HERMES_HOME")
                                    or os.path.expanduser("~/.hermes"))


def hscc_gateway_env(root=None):
    """The HSCC-owned env block, as measured on the live 2026-12-12 plist.

    String values, because launchd hands env through as strings. Each key
    names its consumer so a future reader can check the default against the
    code that reads it.
    """
    return {
        # hscc dispatch caps — read by the gateway-spawned dispatcher path
        # (enable_plugins MAX_IN_PROGRESS / _PER_PROFILE are the consumers;
        # their env defaults are looser, this block is the fleet answer).
        "HSCC_MAX_IN_PROGRESS": "10",
        "HSCC_MAX_IN_PROGRESS_PER_PROFILE": "3",
        # memori augmentation route — memori_byodb/local_augmentation.py
        # (_DEFAULT_URL/_DEFAULT_MODEL are the consumer defaults; the
        # gateway block pins the orchestrator model on the :4000 proxy).
        "HSCC_MEMORI_AUGMENT_MODEL": "orchestrator-model",
        "HSCC_MEMORI_AUGMENT_URL": "http://127.0.0.1:4000/v1/chat/completions",
        # the Hermes venv, so gateway-spawned children keep the pinned
        # interpreter regardless of launchd's minimal PATH tail.
        "VIRTUAL_ENV": os.path.join(root or _hermes_home_root(),
                                    "hermes-agent", "venv"),
    }


def _is_hole(value):
    """Missing / null / empty-string env value — a hole to fill.

    Any non-empty value (even one we disagree with) is an operator
    statement: fill-missing, never clobber.
    """
    return value is None or (isinstance(value, str) and not value.strip())


def preserve_gateway_env(plist_path=None, dry_run=False):
    """Re-assert the HSCC env block on the gateway plist. Never creates one.

    Returns a JSON-serialisable report with ``status``:

    - ``no-plist``            — nothing installed at that path; left absent.
    - ``unreadable``          — cannot parse, or EnvironmentVariables is a
                                non-mapping; left byte-identical, caller warns.
    - ``already-asserted``    — every HSCC key present (or operator-set);
                                nothing written (the steady state, and the
                                repeat-run answer).
    - ``re-asserted``         — missing keys filled; a backup was taken and
                                a reload is required.

    plus ``plist_path``, ``added`` (keys re-asserted), ``kept`` (keys left
    as found). ``dry_run`` performs neither the backup nor the write and
    reports the would-be fill as ``would-assert``.
    """
    path = plist_path or _gateway_plist_path()
    report = {"status": None, "plist_path": path, "added": [], "kept": []}

    try:
        with open(path, "rb") as fh:
            data = plistlib.load(fh)
    except FileNotFoundError:
        report["status"] = "no-plist"
        return report
    except Exception as exc:                             # noqa: BLE001
        report["status"] = "unreadable"
        report["error"] = f"cannot parse plist: {exc}"
        return report
    if not isinstance(data, dict):
        report["status"] = "unreadable"
        report["error"] = (f"plist root is {type(data).__name__}, not a mapping")
        return report

    want = hscc_gateway_env()
    env = data.get("EnvironmentVariables")
    if env is None:
        env = {}
    elif not isinstance(env, dict):
        report["status"] = "unreadable"
        report["error"] = (f"EnvironmentVariables is {type(env).__name__}, "
                           "not a mapping — left as the operator set it")
        return report

    for key, val in want.items():
        if _is_hole(env.get(key)):
            report["added"].append(key)
        else:
            report["kept"].append(key)

    if not report["added"]:
        report["status"] = "already-asserted"
        return report
    if dry_run:
        report["status"] = "would-assert"
        return report

    # A real repair: backup first, then a minimal change to the parsed dict —
    # every non-HSCC key of the plist rides through plistlib untouched.
    try:
        backup_util.backup_file(path)
    except OSError as exc:
        report["status"] = "unreadable"
        report["error"] = f"backup failed, plist left byte-identical: {exc}"
        return report
    for key in report["added"]:
        env[key] = want[key]
    data["EnvironmentVariables"] = env
    tmp = path + ".hscc-tmp"
    try:
        with open(tmp, "wb") as fh:
            plistlib.dump(data, fh)                      # XML, live format
        os.replace(tmp, path)
    except OSError as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        report["status"] = "unreadable"
        report["error"] = f"write failed, plist left untouched: {exc}"
        report["added"] = []
        return report
    report["status"] = "re-asserted"
    report["reload_required"] = True
    return report


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Re-assert the HSCC env block on the gateway launchd "
                    "plist (fill-missing only; never creates, never clobbers).")
    ap.add_argument("--plist", default=None,
                    help="override the plist path (tests/repair; default: "
                         "~/Library/LaunchAgents/ai.hermes.gateway.plist)")
    ap.add_argument("--dry-run", action="store_true",
                    help="report what would be re-asserted without backup "
                         "or write")
    args = ap.parse_args(argv)
    report = preserve_gateway_env(plist_path=args.plist,
                                  dry_run=args.dry_run)
    if report["status"] == "unreadable":
        print(f"[WARN] gateway plist: {report['error']}", file=sys.stderr)
    print(json.dumps(report, sort_keys=True))
    return 1 if report["status"] == "unreadable" else 0


if __name__ == "__main__":
    sys.exit(main())
