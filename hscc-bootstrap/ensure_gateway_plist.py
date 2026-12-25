"""Re-assert the HSCC invariants on the Hermes gateway launchd plist.

WHY THIS FILE EXISTS
--------------------
``~/Library/LaunchAgents/ai.hermes.gateway.plist`` is the job the fleet is
launched under, and HSCC depends on three things about it that Hermes' own
generator does NOT produce:

  1. the unscoped Label ``ai.hermes.gateway`` — every supervisor transport and
     restart hint in this repo names that exact label
     (``gateway_liveness.GATEWAY_LAUNCHD_LABEL``,
     ``hscc-cluster/gateway_restart.py``, ``install/hscc-skills/hscc/SKILL.md``,
     ``docs/FLEET.md``). A profile-scoped Label orphans the job they all kick.
  2. a runtime-venv ProgramArguments — ``<venv>/bin/python -m hermes_cli.main
     gateway run``. That is the argv shape
     ``gateway_liveness.argv_is_gateway`` recognises and the shape
     ``hscc_daemon`` has always read back off the live job. Since
     t_2b16f873 it is additionally the shape Hermes' OWN verifier accepts —
     the historical ``--replace`` tail is NOT (see invariant 4).
  3. the HSCC ``EnvironmentVariables`` block — the concurrency caps and the
     memori-augment pair the gateway's own children inherit, plus
     ``VIRTUAL_ENV``. ``flightdeck/commands/doctor.py`` READS that pair out of
     this plist to answer whether memory augmentation is wired, so a dropped
     block is a silently-degraded fleet, not just a cosmetic diff.
  4. Hermes' service identity (t_2b16f873) — two rules Hermes' verifier
     (:mod:`hermes_cli.gateway_runtime_service_identity`, measured
     929eeefd902) enforces on this job before it lets ANY client attach:
     the unsuffixed root job must set ``HERMES_SUPERVISED_CHILD``
     (``verify_launchd_loaded`` / ``verify_launchd_plist``), and the command
     must be exactly ``gateway run`` plus ``{--quiet, --external-supervisor}``
     after an optional ``--profile`` selector (``verify_gateway_argv``
     :162-165). While either rule breaks, a worker's ``connect_gateway``
     dies with ``service_identity_unverified`` the moment no ready owner is
     attachable — the window a gateway restart opens (parent t_dfaa5a75
     reproduced both arms on a throwaway label, live job never touched).
     This invariant is a deliberate SYNTACTIC mirror of those two rules:
     Hermes additionally resolves a ``--profile`` value against the job's
     home, a runtime question that stays Hermes' to answer.

As of the 1.0.2 deps cutover this plist is a pre-1.0.2 artifact left in place
deliberately: regenerating it with the shipped generator was measured to swap
in a JS-wrapper exec, scope the Label to a profile, move WorkingDirectory, and
DROP the whole env block (docs/RELEASE-PLAN-hermes-1.0-deps.md section 7(e)).
The operator decision recorded there is that regeneration never runs on this
host. That leaves the file with no owner and Hermes' ``gateway status`` with a
standing "service definition stale" warning — which is exactly the invitation
to run the command that would break 1, 2 and 3.

WHAT THIS DOES
--------------
Posture: RE-ASSERT, not own. This module renders nothing from scratch and has
no golden copy of the plist. It reads the live document, verifies ONLY the
three invariants above, and repairs exactly those. Everything Hermes owns —
log paths, WorkingDirectory, RunAtLoad, KeepAlive, ``PATH`` — is left byte for
byte as it is, so a bootstrap run can never stomp a legitimate upstream change.

Every value is DERIVED, never hardcoded, and nothing is ever invented:

  * ``HERMES_HOME``  — from the live plist, else ``$HERMES_HOME``, else ``~/.hermes``.
  * the venv         — from the live ``VIRTUAL_ENV``, else
    ``<HERMES_HOME>/hermes-agent/venv`` (the layout every other bootstrap
    stage resolves with its own venv ladder).
  * the memori-augment pair — PRESERVED if present. If absent it is reported as
    a manual gap and left absent: a chat-completions URL and a model name are
    operator routing decisions, and a default here would point the whole
    fleet's memory augmentation somewhere nobody chose.
  * the concurrency caps — PRESERVED if present, else taken from the
    environment a bootstrap run may carry, else reported as a manual gap.

SAFE BY DEFAULT
---------------
Read-only unless ``--apply`` is passed, like every other installer here. With
``--apply`` it writes a timestamped backup of the original first, then
replaces atomically (tmp + ``os.replace``). It never calls ``launchctl``:
loading/unloading the job is an operator action, and a plist edit only takes
effect on the next reload — which ``reload_required`` reports rather than
performs.

Exit codes: 0 = in sync, or repaired, or drift reported without ``--apply``;
1 = the plist could not be read, parsed, or written (fail loud; a gateway
plist this team cannot read is never silently treated as fine).
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import plistlib
import sys

GATEWAY_LABEL = "ai.hermes.gateway"

#: The HSCC-owned EnvironmentVariables keys, grouped by repair policy.
PRESERVED_ENV_KEYS = (
    "HSCC_MAX_IN_PROGRESS",
    "HSCC_MAX_IN_PROGRESS_PER_PROFILE",
    "HSCC_MEMORI_AUGMENT_URL",
    "HSCC_MEMORI_AUGMENT_MODEL",
)
#: Keys whose value this module is allowed to derive and therefore restore.
DERIVED_ENV_KEYS = ("HERMES_HOME", "VIRTUAL_ENV")

#: Hermes' verifier demands this variable on the unsuffixed root job before
#: any client may attach (both of its branches; this job IS the unsuffixed
#: label, so the gate at ``home.parent.name != "profiles"`` always applies).
#: The value is the literal Hermes' own generator writes
#: (``gateway_launchd.py:439``): a "1", never anything this module invents.
SUPERVISED_CHILD_KEY = "HERMES_SUPERVISED_CHILD"
SUPERVISED_CHILD_VALUE = "1"
#: The COMPLETE flag set ``verify_gateway_argv`` permits after ``gateway run``
#: (:162-165, measured 929eeefd902). The mirror never widens without Hermes
#: moving first; that is the point of the two literal entries.
VERIFIER_ALLOWED_FLAGS = frozenset({"--quiet", "--external-supervisor"})
#: Selectors Hermes consumes (selector + value) before the allow-set check.
_VERIFIER_SELECTORS = ("--profile", "-p")

_LAUNCHD_PLIST_RELPATH = ("Library", "LaunchAgents", "ai.hermes.gateway.plist")
_GITHUB_SAFE_TS = "%Y%m%d-%H%M%S"


def plist_path(home=None) -> str:
    """Absolute path of the gateway launchd plist for a home directory."""
    root = home if home is not None else os.path.expanduser("~")
    return os.path.join(root, *_LAUNCHD_PLIST_RELPATH)


def _is_python_argv_token(tok: str) -> bool:
    return tok.rsplit("/", 1)[-1] in ("python", "python3")


def _looks_like_profile_home(path: str) -> bool:
    """True for ``…/.hermes/profiles/<name>``-shaped homes.

    Measured, not theoretical: run from a worker session, this module's own
    environment has ``HERMES_HOME`` at a PROFILE (``…/.hermes/profiles/<p>``),
    not at the Hermes root. A gateway launched with a profile home multiplexes
    profiles and reads that profile's plugins and config — a fleet-wide
    regression from one bootstrap run, so an env value of that shape is never
    baked into the job definition.
    """
    return "profiles" in (path or "").split(os.sep)


def _root_hermes_home() -> str:
    """The Hermes ROOT this host's gateway should run under.

    ``$HERMES_HOME`` when it names a root; otherwise ``<HOME>/.hermes``, which
    is the root by layout. Never a profile.
    """
    cand = (os.environ.get("HERMES_HOME") or "").strip()
    if cand and not _looks_like_profile_home(cand):
        return cand
    return os.path.join(os.path.expanduser("~"), ".hermes")


def _hermes_home_from(doc: dict) -> str:
    """``HERMES_HOME`` for this job: the live plist wins, else the root.

    The document's own value is the operator's answer and is never overridden;
    it is only filled in when absent.
    """
    env = doc.get("EnvironmentVariables") or {}
    home = (env.get("HERMES_HOME") or "").strip()
    return home or _root_hermes_home()


def _venv_from(doc: dict, hermes_home: str) -> str:
    env = doc.get("EnvironmentVariables") or {}
    venv = (env.get("VIRTUAL_ENV") or "").strip()
    if venv:
        return venv
    return os.path.join(hermes_home, "hermes-agent", "venv")


def expected_program_arguments(doc: dict) -> list:
    """The runtime-venv argv the fleet launches, derived from the live doc.

    Deliberately identity-clean: no ``--replace`` (t_2b16f873 —
    ``verify_gateway_argv`` refuses it; Hermes' own generator never writes
    it), so a full-argv repair can never re-introduce the violation.
    """
    home = _hermes_home_from(doc)
    venv = _venv_from(doc, home)
    return [os.path.join(venv, "bin", "python"),
            "-m", "hermes_cli.main", "gateway", "run"]


# ── invariant checks ────────────────────────────────────────────────────────

def check_label(doc: dict) -> dict:
    """Invariant 1: the Label is the unscoped job name every consumer names."""
    actual = doc.get("Label")
    return {
        "invariant": "label",
        "ok": actual == GATEWAY_LABEL,
        "actual": actual,
        "expected": GATEWAY_LABEL,
    }


def _argv_tokens(argv) -> list:
    return [str(a) for a in (argv or [])]


def argv_is_runtime_venv_gateway(argv, venv: str) -> bool:
    """True if argv is the venv-python direct launch of ``gateway run``.

    Token-based, mirroring ``gateway_liveness.argv_is_gateway``: a wrapper
    (``/usr/bin/osascript``, a shell) or the CLI-wrapper form is NOT this
    shape. The adjacency requirement on ``gateway run`` is what stops an argv
    that merely mentions the words from passing.
    """
    toks = _argv_tokens(argv)
    if len(toks) < 5:
        return False
    if toks[0] != os.path.join(venv, "bin", "python"):
        return False
    if not _is_python_argv_token(toks[0]):
        return False
    if toks[1:3] != ["-m", "hermes_cli.main"]:
        return False
    rest = toks[3:]
    return any(a == "gateway" and b == "run" for a, b in zip(rest, rest[1:]))


def check_program_arguments(doc: dict) -> dict:
    """Invariant 2: a runtime-venv direct gateway argv, no wrapper in front."""
    argv = _argv_tokens(doc.get("ProgramArguments"))
    home = _hermes_home_from(doc)
    venv = _venv_from(doc, home)
    expected = expected_program_arguments(doc)
    ok = argv_is_runtime_venv_gateway(argv, venv)
    return {
        "invariant": "program_arguments",
        "ok": ok,
        "actual": argv,
        "expected": expected,
        # A wrapper is only restorable when its venv is one we can name.
        "fixable": bool(venv),
    }


def check_env(doc: dict) -> dict:
    """Invariant 3: the HSCC EnvironmentVariables block is intact.

    Two verdicts, deliberately kept apart:

    ``ok``       every HSCC key carries a value. False is DRIFT — reported.
    ``restored`` the keys this module can put back itself (the derived pair)
                 are present. This is what decides whether a repair SUCCEEDED:
                 a preserved key this module refuses to invent stays reported
                 as ``manual`` forever rather than being scored as a failure
                 the module can never clear.

    It never supplies a value for the memori-augment pair — that pair is a
    routing decision, and inventing one is worse than a reported gap.
    """
    env = doc.get("EnvironmentVariables") or {}
    missing = [k for k in PRESERVED_ENV_KEYS if not (env.get(k) or "").strip()]
    derived_missing = [k for k in DERIVED_ENV_KEYS
                       if not (env.get(k) or "").strip()]
    return {
        "invariant": "env_block",
        "ok": not missing and not derived_missing,
        "restored": not derived_missing,
        "missing": missing + derived_missing,
        "manual": missing,
        "derived": derived_missing,
    }


def _verifier_command(argv):
    """Hermes' filter over our argv shape, or None if unparseable to it.

    Hermes' ``verify_gateway_argv`` sees the args AFTER the entry
    executable/module, with ``--profile``/``-p`` selectors consumed
    selector-and-value. This mirror only parses the module-invocation shape
    (``-m hermes_cli.main``) — a wrapper argv is the ``program_arguments``
    invariant's to report, never this one's to guess at.

    Returns ``(filtered, error)``; a dangling selector is the one input that
    Hermes calls an unverified command rather than a consumed pair, and it
    arrives as ``error`` naming it.
    """
    toks = _argv_tokens(argv)
    if toks[1:3] != ["-m", "hermes_cli.main"]:
        return None, None
    filtered, rest, i = [], toks[3:], 0
    while i < len(rest):
        tok = rest[i]
        if tok.startswith("--profile="):
            i += 1                             # consumed whole
            continue
        if tok in _VERIFIER_SELECTORS:
            if i + 1 >= len(rest):
                return None, f"{tok} has no value"
            i += 2
            continue
        filtered.append(tok)
        i += 1
    return filtered, None


def check_service_identity(doc: dict) -> dict:
    """Invariant 4: Hermes' service-identity verifier would accept this job.

    Two problems are reportable, and the point of ONE invariant for both is
    that the repair fixes both — Hermes' branches check them in opposite
    order (loaded: var first; disk: argv first), so an operator reading one
    message does not know the other rule is ALSO broken (t_dfaa5a75 measured
    exactly that asymmetry on the live job).

    Deliberately no ``manual`` face: both surfaces are fully restorable here
    (the value is Hermes' own literal; the argv repair only DROPS tokens),
    so an identity drift is a repair this module can always complete.
    """
    problems = []
    env = doc.get("EnvironmentVariables") or {}
    if not (env.get(SUPERVISED_CHILD_KEY) or "").strip():
        problems.append(SUPERVISED_CHILD_KEY)

    filtered, error = _verifier_command(doc.get("ProgramArguments"))
    if error:
        problems.append(error)
    elif filtered is not None:
        if filtered[:2] != ["gateway", "run"]:
            problems.append("not-gateway-run: "
                            + (" ".join(filtered[:2]) or "no command"))
        problems.extend(t for t in filtered[2:]
                        if t not in VERIFIER_ALLOWED_FLAGS)
    return {
        "invariant": "service_identity",
        "ok": not problems,
        "problems": problems,
    }


def _identity_clean_argv(argv):
    """Strip exactly the identity-disallowed tokens; keep everything else.

    An identity-only drift must not rewrite a whole valid argv — the same
    "only the drifted surface" rule as the Label repair: an operator
    ``--quiet`` or a consumed ``-p`` pair rides along byte-identical, and the
    disallowed tokens (``--replace`` et al.) are the only things removed.
    Idempotent by construction: a clean argv is returned token-identical.
    """
    toks = _argv_tokens(argv)
    filtered, error = _verifier_command(toks)
    if filtered is None:
        return toks                      # not this invariant's shape to fix
    out = toks[:3]                       # python, -m, hermes_cli.main
    rest, i = toks[3:], 0
    while i < len(rest):
        tok = rest[i]
        if tok.startswith("--profile="):
            out.append(tok)              # consumed selector: keep verbatim
            i += 1
            continue
        if tok in _VERIFIER_SELECTORS:
            if i + 1 >= len(rest):
                break                    # dangling selector: drop it, and stop
            out.extend((tok, rest[i + 1]))
            i += 2
            continue
        if tok == "gateway" or tok == "run" or tok in VERIFIER_ALLOWED_FLAGS:
            out.append(tok)
            i += 1
            continue
        i += 1                           # the disallowed token: dropped
    return out


def _derived_env(doc: dict) -> dict:
    home = _hermes_home_from(doc)
    return {
        "HERMES_HOME": home,
        "VIRTUAL_ENV": _venv_from(doc, home),
    }


def check_document(doc: dict) -> dict:
    """Run the three invariants over a parsed plist document (no I/O).

    Returns ``{"ok": bool, "invariants": [...], "manual": [...]}``.
    """
    invariants = [check_label(doc), check_program_arguments(doc),
                  check_env(doc), check_service_identity(doc)]
    manual = []
    for inv in invariants:
        manual.extend(inv.get("manual") or [])
    return {"ok": all(i["ok"] for i in invariants),
            "invariants": invariants,
            "manual": manual}


def _apply_repairs(doc: dict, checked: dict) -> dict:
    """Return a NEW document with the drifted HSCC surfaces restored.

    Only ever touches a surface `check_document` reported as drifted — every
    other key of the live document, and every HSCC surface already in posture,
    is carried over untouched. An operator flag on an otherwise-valid
    ProgramArguments (``-p qa``, say) therefore survives a Label repair.
    """
    out = dict(doc)
    drifted = {i["invariant"] for i in checked["invariants"] if not i["ok"]}

    if "label" in drifted:
        out["Label"] = GATEWAY_LABEL
    if "program_arguments" in drifted:
        out["ProgramArguments"] = expected_program_arguments(doc)

    env = dict(out.get("EnvironmentVariables") or {})
    for key, value in _derived_env(doc).items():
        if not (env.get(key) or "").strip():
            env[key] = value
    # Caps may arrive from the environment a bootstrap run carries. Absent
    # there too, they stay absent and stay reported — see check_env.
    for key in ("HSCC_MAX_IN_PROGRESS", "HSCC_MAX_IN_PROGRESS_PER_PROFILE"):
        if not (env.get(key) or "").strip():
            from_env = (os.environ.get(key) or "").strip()
            if from_env:
                env[key] = from_env
    if "service_identity" in drifted:
        # Both faces are fully restorable (see check_service_identity): the
        # variable takes Hermes' own literal, and the argv repair is a
        # SURGICAL strip of the disallowed tokens — never a rewrite — unless
        # the program_arguments invariant already decided the whole argv is
        # wrong, in which case expected_program_arguments (identity-clean by
        # construction) replaced it above and there is nothing to strip.
        env[SUPERVISED_CHILD_KEY] = SUPERVISED_CHILD_VALUE
        if "program_arguments" not in drifted:
            out["ProgramArguments"] = _identity_clean_argv(
                out.get("ProgramArguments"))
    if env:
        out["EnvironmentVariables"] = env
    return out


# ── the one entry point ─────────────────────────────────────────────────────

def ensure_gateway_plist(*, path=None, home=None, apply=False) -> dict:
    """Check the gateway plist; with ``apply``, restore the HSCC invariants.

    Args:
        path:  plist to act on. Tests pass a temp path; ``home`` is the other
               sandbox lever. NEVER defaults to the operator's file when a
               test wants one — pass it explicitly.
        home:  home directory whose ``Library/LaunchAgents/`` holds the plist.
        apply: write. Without it this function performs NO write at all.

    Returns a JSON-serialisable verdict: ``ok``, ``action``
    (``in-sync`` | ``would-repair`` | ``repaired`` | ``error``), the
    per-invariant detail, any ``manual`` keys this module will not invent a
    value for, the ``backup`` path when a write happened, and
    ``reload_required`` — an edit only reaches the running job on an operator
    reload, which this module deliberately never performs.
    """
    target = path or plist_path(home)
    result = {"path": target, "ok": False, "action": "error",
              "invariants": [], "manual": [], "backup": None,
              "reload_required": False, "error": None}

    try:
        with open(target, "rb") as f:
            doc = plistlib.load(f)
    except FileNotFoundError:
        result["error"] = (f"no gateway plist at {target} — the launchd job is "
                           "not installed; nothing to re-assert")
        return result
    except (OSError, plistlib.InvalidFileException, ValueError) as exc:
        # Unreadable/unparseable: report and stop. Re-writing a plist we
        # cannot read would destroy the only record of the operator's values.
        result["error"] = f"could not read {target}: {exc}"
        return result
    if not isinstance(doc, dict):
        result["error"] = f"{target} is not a plist dict — refusing to touch it"
        return result

    checked = check_document(doc)
    result["invariants"] = checked["invariants"]
    result["manual"] = checked["manual"]
    drift = [i["invariant"] for i in checked["invariants"] if not i["ok"]]

    if not drift:
        result["ok"] = True
        result["action"] = "in-sync"
        return result

    if not apply:
        result["action"] = "would-repair"
        return result

    new_doc = _apply_repairs(doc, checked)
    stamp = _dt.datetime.now().strftime(_GITHUB_SAFE_TS)
    backup = f"{target}.bak-{stamp}"
    tmp = f"{target}.hscc-tmp"
    try:
        with open(target, "rb") as src, open(backup, "wb") as dst:
            dst.write(src.read())
        with open(tmp, "wb") as f:
            plistlib.dump(new_doc, f)
        os.replace(tmp, target)
    except OSError as exc:
        result["error"] = f"could not write {target}: {exc}"
        result["action"] = "error"
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        return result

    # Re-read, not re-derive: the verdict is what is now ON DISK.
    rechecked = ensure_gateway_plist(path=target, apply=False)
    result["backup"] = backup
    result["reload_required"] = True
    result["invariants"] = rechecked["invariants"]
    result["manual"] = rechecked["manual"]
    if not _restored(rechecked["invariants"]):
        # Our own write did not land the derived values, so the plist is NOT in
        # the posture this call is claiming. Say so and fail loud — the
        # operator's original is safe in the backup.
        result["action"] = "repaired-unverified"
        result["error"] = ("wrote the plist but the derived values are still "
                           f"absent — original preserved at {backup}")
        return result
    result["ok"] = bool(rechecked["ok"])
    result["action"] = "repaired"
    return result


def _restored(invariants: list) -> bool:
    """Did every invariant this module CAN restore now hold?

    ``check_env`` is the only one with a separate ``restored`` verdict: its
    preserved keys are operator values, so their absence is a reported gap,
    never a repair that failed.
    """
    return all(i.get("restored", i["ok"]) for i in invariants)


#: Exit codes bootstrap.sh distinguishes. 0 = nothing to do, 10 = drift this
#: module can act on (re-run with --apply) or an operator value still missing,
#: 1 = the plist could not be read/parsed/written.
RC_OK = 0
RC_DRIFT = 10
RC_ERROR = 1


def _summary_line(res: dict) -> str:
    """One ``ACTION|detail`` line for bootstrap.sh's ok/warn printers."""
    action = res.get("action", "error")
    parts = []
    if res.get("error"):
        parts.append(res["error"])
    pending = list(res.get("manual") or [])
    if pending:
        parts.append("operator value(s) still absent: " + ", ".join(pending))
    if action in ("would-repair",):
        parts.append("drift on: " + ", ".join(
            i["invariant"] for i in res.get("invariants", []) if not i["ok"]))
    return f"{action.upper()}|" + ("; ".join(parts) or "no drift")


def exit_code_for(res: dict) -> int:
    """Map a verdict to the exit code bootstrap.sh reads."""
    action = res.get("action")
    if action in ("in-sync", "repaired"):
        return RC_OK if res.get("ok") else RC_DRIFT
    if action == "would-repair":
        return RC_DRIFT
    return RC_ERROR


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        allow_abbrev=False,
        description="Re-assert the HSCC invariants on the gateway launchd "
                    "plist. Read-only without --apply; never touches the "
                    "service manager.",
    )
    ap.add_argument("--apply", action="store_true",
                    help="write the repairs (backup-then-replace). "
                         "Without this flag NOTHING is written.")
    ap.add_argument("--path", default=None,
                    help="plist to act on (default: the LaunchAgents path)")
    ap.add_argument("--home", default=None,
                    help="home directory to resolve the LaunchAgents path "
                         "under — the sandbox lever for tests")
    args = ap.parse_args(argv)

    res = ensure_gateway_plist(path=args.path, home=args.home,
                               apply=args.apply)
    print(json.dumps(res, indent=2, sort_keys=True))
    print(_summary_line(res))
    return exit_code_for(res)


if __name__ == "__main__":
    sys.exit(main())
