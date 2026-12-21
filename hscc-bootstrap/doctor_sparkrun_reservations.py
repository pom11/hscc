"""Doctor coverage for stale sparkrun reservations (t_7dd19947, t_5f419e01,
t_1df8accd).

The defect this row exists for: a killed sparkrun client leaves a reservation
row in sparkrun's operations ledger whose owner pid is dead, and the NEXT
launch/proxy start then fails ``Execution resources are busy or require
reconciliation after an interrupted operation`` (what blocked the .244
orchestrator launch during the template switch). Nothing in hscc could see
those reservations, so a stale one read as real contention and the only
recovery was operator archaeology.

ONE RULE DECIDES THIS FILE
--------------------------
**Ask liveness where the OWNER PROCESS LIVES — and a ledger is only readable
from the machine that owns it.** RT-4 (t_1df8accd) states where that actually
is: by fleet design the sparkrun CLIENT runs on the CONTROL HOST. Nodes are
targets of sparkrun's remote execution, not sparkrun clients — they install
no ``sparkrun`` CLI and hold no ``operations.sqlite3``. The earlier shape of
this row probed each node anyway (v1 node-only, v2 node+local), and
production answered it: all four DGX nodes returned
``sparkrun CLI not found on this node``, every doctor run, forever. That is
not a fault to retry around — it is the row asking a question the node has no
way to answer, and an UNVERIFIABLE row that can never verify is noise that
trains the operator to ignore the row.

So the probe reads reservations WHERE THEY LIVE: here, on the control host,
under hscc's own sparkrun venv python (``hscc_daemon.sparkrun_bin``, the
interpreter hscc already resolves for local sparkrun work — the
``hscc_daemon/health.py`` ``_SPARKRUN_STATUS_SCRIPT`` pattern of "run the
script under sparkrun's own interpreter"). That is not a convenience target:
it is where every claim in this fleet is actually recorded, including the
incident's own row — ``process {"pid": 71357, "platform": "darwin"}`` in
``~/.config/sparkrun/operations.sqlite3`` on the gateway Mac. A row's
``resource`` may name a cluster node (``host:…``) while the LEDGER holding
the claim — and the owner process — are right here.

The node leg is REMOVED, not merely demoted. Keeping a probe that is
UNVERIFIABLE by construction would keep reporting "nodes NOT verified" over
state that does not exist to verify, and would leave a second transport
(clusterlib's ssh door) imported for a leg that can never answer.

**The ledger is sparkrun's.** hscc never opens ``operations.sqlite3``. It
calls the two documented sparkrun functions — the same payload
``health.py``-style execution already proves out:

* ``sparkrun.core.coordination.reservations(root)`` — every claim, each with
  ``{owner, resource, process, alive}``. ``alive`` is sparkrun's OWN verdict
  (``process_identity.alive``), made by this host about this host's
  processes — which is exactly the pairing the delete-guard needs.
* ``sparkrun.core.coordination.reconcile_reservation(root, owner,
  acknowledge_effects=True)`` — releases ONE owner's claims and REFUSES
  (``ResourceBusy``) if that owner turns out alive; it re-checks liveness
  inside its own ``BEGIN IMMEDIATE`` transaction, so the delete is guarded by
  sparkrun's code, not by ours. The release is per-owner and idempotent.

``acknowledge_effects=True`` is passed only on the ``--fix`` path, where the
operator asked for the release with their own command line; the probe mode
writes nothing at all.

TRANSPORT: one door — ``subprocess`` exec'ing the resolved sparkrun venv
interpreter with the payload, on this machine. Resolution is the ONE
resolver (``resolve_local_python``) at EXEC time.

Inside a pytest process the door REFUSES to exist — a suite that forgot to
inject ``local_runner`` gets an honest UNVERIFIABLE row, never a subprocess
reading the OPERATOR'S OWN ledger. No test ever spawns a process or names a
real ledger path.
"""

from __future__ import annotations

import json
import os
import subprocess  # the only door: exec sparkrun's own interpreter, here
import sys
from typing import Any, Callable, Dict, List, Optional

# The in-suite fence is ONE predicate, shared with the row registry: see
# ``doctor_rows.under_pytest`` for why the module-local test is not enough.
import doctor_rows  # flat sibling, next to this module (hscc-bootstrap/)

CHECK_NAME = "sparkrun reservations (stale execution claims)"

#: Verdicts. Deliberately keep "answered, nothing stale" apart from
#: "never answered" — the second is never ok=True.
V_OK = "ok"              # answered: no dead-owner claim anywhere
V_STALE = "stale"        # answered: >=1 reservation whose owner is DEAD
V_LIVE = "live"          # answered: only reservations with LIVE owners
V_ERROR = "error"        # cannot tell: runner/script failure (never ok)

PROBE_MODE = "probe"
RECONCILE_MODE = "reconcile"

#: Runs under sparkrun's own venv python — hscc's own, HERE. argv: mode,
#: owner. Only the two documented coordination calls are named here; the
#: sqlite schema is never touched, and never needs to be, because sparkrun
#: answers ``alive`` for us wherever the payload runs.
_PROBE_PY = (
    "import json,sys\n"
    "from sparkrun.core.config import SparkrunConfig\n"
    "from sparkrun.core.coordination import reservations,reconcile_reservation\n"
    "mode=sys.argv[1]\n"
    "root=str(SparkrunConfig().config_path.parent)\n"
    "if mode=='probe':\n"
    "    print(json.dumps({'mode':mode,'reservations':reservations(root)}))\n"
    "elif mode=='reconcile':\n"
    "    owner=sys.argv[2]\n"
    "    try:\n"
    "        reconcile_reservation(root,owner,acknowledge_effects=True)\n"
    "    except LookupError:\n"
    "        print(json.dumps({'mode':mode,'owner':owner,'released':False,'error':'not-found'}))\n"
    "    except (ValueError,RuntimeError) as exc:\n"
    "        print(json.dumps({'mode':mode,'owner':owner,'released':False,'error':str(exc)}))\n"
    "    else:\n"
    "        print(json.dumps({'mode':mode,'owner':owner,'released':True}))\n"
    "else:\n"
    "    raise SystemExit('unknown mode')\n"
)

#: Label for the control-host ledger. It is a TARGET NAME, not a host: the
#: row's ``resource`` may well name a cluster node while the LEDGER holding
#: the claim — and the owner process — are right here. "local" is what an
#: operator reads in the doctor output.
LOCAL_TARGET = "local"


def _checked_mode_owner(mode: str, owner: str) -> None:
    """The ONE validation gate every command builder passes through.

    Mode is a closed set; an owner is a bare hex token. Both are
    interpolated into an executed command, so there is no general string
    path into it — a bad value raises here, before anything is built, let
    alone run.
    """
    if mode not in (PROBE_MODE, RECONCILE_MODE):
        raise ValueError(f"unknown mode {mode!r}")
    if owner and not all(ch in "0123456789abcdef" for ch in owner):
        raise ValueError(f"refusing to interpolate a non-hex owner {owner!r}")


def local_argv(mode: str, owner: str = "") -> List[str]:
    """The exact payload argv for *mode*: the embedded python, run HERE.

    No shell and no base64 — a ``subprocess`` exec takes an argv list, so the
    payload needs no quoting at all.

    The interpreter is deliberately ABSENT. "Which python can
    ``import sparkrun``" is a machine fact, and it is resolved by exactly one
    resolver in this repo (``resolve_local_python``) at EXEC time — see
    ``_default_local_runner``. Keeping it out of the argv is also what lets a
    test inject a fake runner without ever touching the filesystem.
    """
    _checked_mode_owner(mode, owner)
    return ["-c", _PROBE_PY, mode, owner]


def _refused_transport(reason: str) -> Callable[[Any, int], Dict[str, Any]]:
    """A runner that only ever reports the fault — never an ok.

    Command-agnostic on purpose: the refusal answers any argv the same way.
    """
    def run(_command: Any, _timeout: int) -> Dict[str, Any]:
        return {"ok": False, "stdout": "", "code": None, "stderr": reason}
    return run


def _normalize(res: Any) -> Dict[str, Any]:
    """Coerce whatever a fake runner returned into the dict contract."""
    if not isinstance(res, dict):
        return {"ok": False, "stdout": "", "stderr": "", "code": None}
    return {"ok": bool(res.get("ok")), "stdout": res.get("stdout") or "",
            "stderr": res.get("stderr") or "", "code": res.get("code")}


def _last_json(stdout: str) -> Optional[dict]:
    """The JSON document the payload python printed (last JSON line wins).

    Interpreter banner lines ride along on some setups; only a line that
    PARSES is considered, and the LAST such line is the script's answer.
    Nothing parseable -> None, which the caller must report as an error —
    never as "no reservations".
    """
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                data = json.loads(line)
            except ValueError:
                continue
            if isinstance(data, dict):
                return data
    return None


# ── the control-host leg ───────────────────────────────────────────────────

def _load_sparkrun_bin():
    """Import ``hscc_daemon/sparkrun_bin.py`` — the ONE interpreter resolver
    hscc already uses for local sparkrun work.

    Deferred + guarded, the ``doctor._load_hermes_python`` / ``_theme.theme``
    precedent: a bootstrap-only install without hscc_daemon gets None, and the
    caller reports the ledger UNVERIFIABLE rather than hand-rolling a
    second resolver. A second resolver is a second source of drift — and this
    one would be a PATH guess, the exact ``shutil.which`` mistake
    ``sparkrun_bin`` exists to remove (t_b543e530: a supervised PATH has no
    ``~/.local/bin``, so a PATH guess is None, and None here would read as
    "no reservations").
    """
    try:
        from hscc_daemon import sparkrun_bin
        return sparkrun_bin
    except ImportError:
        pass
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    try:
        from hscc_daemon import sparkrun_bin
        return sparkrun_bin
    except ImportError:
        return None


def resolve_local_python() -> Optional[str]:
    """hscc's own sparkrun venv interpreter, or None when genuinely absent.

    Never a PATH-default ``python3``: only sparkrun's own venv can
    ``import sparkrun``, and an unresolvable interpreter is reported as an
    error by the caller — never as an empty ledger.
    """
    sb = _load_sparkrun_bin()
    if sb is None:
        return None
    try:
        return sb.sparkrun_venv_python()
    except OSError:
        return None


def _default_local_runner(resolve_local: Optional[Callable[[], Optional[str]]] = None
                          ) -> Callable[[List[str], int], Dict[str, Any]]:
    """Production runner: exec the payload HERE, under hscc's OWN sparkrun
    venv python — the ``health.py`` ``_SPARKRUN_STATUS_SCRIPT`` shape ("run
    the script under sparkrun's own interpreter"), with the interpreter and
    the ledger on this machine.

    Resolution happens per CALL, never at import: ``sparkrun_bin`` is
    filesystem-based and caches the resolved CLI on purpose (a CLI move is a
    deploy event), so re-asking is cheap and stays correct across a
    mid-process install.

    Refused outright inside a pytest process — this door opens onto the
    operator's own machine: an unfenced suite would run ``reservations()``
    against the REAL ``~/.config/sparkrun/operations.sqlite3``, and on the
    ``--fix`` half it would be one step from ``reconcile_reservation``
    against it. A suite that forgets to inject ``local_runner`` gets an
    error for every command.

    ``resolve_local`` is the resolver seam (a test pins the
    unresolvable-venv path without installing a fake sparkrun).
    """
    if doctor_rows.under_pytest():
        return _refused_transport("production runner refused inside a "
                                  "pytest process — inject local_runner")

    resolve = resolve_local or resolve_local_python

    def run(payload_argv: List[str], timeout: int) -> Dict[str, Any]:
        py = resolve()
        if not py:
            # An unresolvable venv is an ENVIRONMENT fault, reported as one —
            # never a subprocess against a PATH-default python that cannot
            # import sparkrun, and never the false-empty that would clear the
            # way for a launch that then fails.
            return {"ok": False, "stdout": "", "code": None,
                    "stderr": "hscc's sparkrun venv python is unresolvable — "
                              "the local ledger was NOT read"}
        try:
            proc = subprocess.run([py, *payload_argv], capture_output=True,
                                  text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return {"ok": False, "stdout": "", "code": None,
                    "stderr": f"local sparkrun probe timed out after {timeout}s"}
        except OSError as e:
            return {"ok": False, "stdout": "", "code": None,
                    "stderr": f"local sparkrun probe could not exec: {e}"}
        return {"ok": proc.returncode == 0, "stdout": proc.stdout or "",
                "stderr": proc.stderr or "", "code": proc.returncode}
    return run


def check_local(*, run=None, timeout: int = 30) -> Dict[str, Any]:
    """The control host's reservation report: ``{verdict, stale, live,
    error}``.

    The two documented sparkrun calls, run under hscc's own sparkrun venv
    python — so ``alive`` is sparkrun's own ``process_identity`` verdict made
    HERE, against the process table that actually holds these owner pids.
    That pairing is the whole point of the row: a ``platform: "darwin"``
    identity is only comparable on a darwin host, and reading the ledger
    anywhere else reads a LIVE owner as dead.

    ``run`` is the runner seam (``(payload_argv, timeout) -> dict``;
    production = ``subprocess``, which refuses to exist in-suite). A fake
    answers rows whose ``alive`` is judged against THIS host's pids.
    """
    runner = run if run is not None else _default_local_runner()
    return _report_from(runner(local_argv(PROBE_MODE), timeout),
                        what="local probe")


def _report_from(answer: Any, *, what: str) -> Dict[str, Any]:
    """The ONE classification of an answered probe.

    ANY answer we cannot trust — runner failure, no JSON, a non-list
    payload, an unreadable liveness field — is ``error``, which renders
    ok=False. An empty list is the only answer that means "no
    reservations", and it requires the probe to have actually answered.
    """
    res = _normalize(answer)
    if not res["ok"]:
        return {"verdict": V_ERROR,
                "error": f"{what}: {(res['stderr'] or 'probe failed').strip()}",
                "stale": [], "live": []}
    data = _last_json(res["stdout"])
    if data is None or not isinstance(data.get("reservations"), list):
        return {"verdict": V_ERROR,
                "error": f"{what} answered without a reservations list "
                         f"(stdout={(res['stdout'].strip()[:200] or 'empty')!r})",
                "stale": [], "live": []}
    stale, live, unknown = [], [], []
    for row in data["reservations"]:
        if not isinstance(row, dict):
            unknown.append({"owner": "?", "resource": "?", "process": {}})
            continue
        owner = row.get("owner", "?")
        resource = row.get("resource", "?")
        identity = row.get("process") or {}
        pid = identity.get("pid", "?") if isinstance(identity, dict) else "?"
        entry = {"owner": owner, "resource": resource, "pid": pid}
        # The identity's platform rides along ONLY when sparkrun answered one,
        # so a row from a darwin ledger reads with its platform in the
        # handoff — the identity kind that actually lives in this ledger.
        if isinstance(identity, dict) and identity.get("platform"):
            entry["platform"] = identity["platform"]
        if row.get("alive") is True:
            live.append(entry)
        elif row.get("alive") is False:
            stale.append(entry)
        else:
            unknown.append(entry)
    if unknown:
        # sparkrun's own alive field missing/odd: neither dead nor alive.
        # An unknown is NOT deletable and NOT clean — report it as an error
        # naming the rows rather than guessing either way.
        return {"verdict": V_ERROR,
                "error": "reservations with unreadable liveness: "
                         + ", ".join(f"{u['owner']}@{u['resource']}"
                                     for u in unknown),
                "stale": stale, "live": live}
    verdict = V_STALE if stale else (V_LIVE if live else V_OK)
    return {"verdict": verdict, "stale": stale, "live": live, "error": None}


def check(*, local_runner=None, timeout: int = 30) -> Dict[str, Any]:
    """The doctor row: the CONTROL HOST's reservation ledger, read here.

    There is exactly one ledger in this fleet — the sparkrun client runs on
    the control host, and the nodes have nothing to answer (t_1df8accd: the
    old node leg reported UNVERIFIABLE on all four nodes, every run, forever
    — ``sparkrun CLI not found on this node`` is not a fault, it is the
    absence of a client). No cluster hosts list is taken, and none is
    needed: the answer does not depend on the fleet being resolvable.

    Never fatal — a stale reservation blocks a launch, it does not condemn an
    install, and a FATAL row here would hard-stop bootstrap over state the
    operator releases deliberately.
    """
    rep = check_local(run=local_runner, timeout=timeout)
    stale_all = [{**s, "target": LOCAL_TARGET} for s in rep["stale"]]
    live_all = [{**l, "target": LOCAL_TARGET} for l in rep["live"]]
    extra = {"stale": stale_all, "live": live_all}

    if rep["verdict"] == V_STALE:
        named = ", ".join(_named(s) for s in stale_all)
        return _verdict(
            False,
            f"{len(stale_all)} stale reservation(s) — owner pid dead: {named}",
            fix="Release them with `python3 doctor.py --fix` (runs sparkrun's "
                "own reconcile_reservation per dead owner, HERE, where the "
                "ledger and the owner pids live; live owners are never "
                "touched).",
            fatal=False, **extra)
    if rep["verdict"] == V_ERROR:
        return _verdict(
            False,
            f"UNVERIFIABLE — {rep['error']} (state unknown, NOT verified)",
            fix="Resolve hscc's sparkrun venv python on this host "
                "(hscc_daemon.sparkrun_bin); this row never deletes on an "
                "unanswered probe.",
            fatal=False, **extra)
    if live_all:
        return _verdict(True,
                        f"{len(live_all)} reservation(s) live — owners "
                        f"verified on the control host, where they run",
                        fatal=False, **extra)
    return _verdict(True, "no reservations outstanding — control-host ledger "
                          "answered clean", fatal=False, **extra)


def _named(row: Dict[str, Any]) -> str:
    """One stale row, stated so an operator can act: what it claims, who owns
    it, the pid that is gone, and WHICH MACHINE holds that ledger."""
    return (f"{row['resource']} owner {row['owner']} pid {row['pid']} "
            f"on {row['target']}")


def _verdict(ok: bool, detail: str, *, fix: str = "", fatal: bool = False,
             **extra) -> Dict[str, Any]:
    out = {"name": CHECK_NAME, "ok": ok, "detail": detail, "fix": fix,
           "fatal": fatal}
    out.update(extra)
    return out


def release_stale(*, local_runner=None, timeout: int = 30) -> List[str]:
    """``--fix`` half: reconcile ONLY dead-owner reservations. Returns
    human-readable fix lines (empty when there is nothing to release).

    Order is deliberate: PROBE first (fresh verdict, this call), then release
    exactly the dead owners, one ``reconcile_reservation`` per owner, HERE —
    the machine that owns the ledger and the owner pids. sparkrun re-checks
    liveness inside its own transaction and raises ``ResourceBusy`` if the
    owner came back alive — such an owner is reported as left alone, never
    forced. Nothing here deletes an alive reservation, a whole table, or
    anything on an unanswered probe: "we could not look" never licenses a
    delete.
    """
    lines: List[str] = []
    lrun = local_runner if local_runner is not None else _default_local_runner()
    rep = _report_from(lrun(local_argv(PROBE_MODE), timeout),
                       what="local probe")
    return _release_target(LOCAL_TARGET, rep, lrun,
                           lambda owner: local_argv(RECONCILE_MODE, owner),
                           timeout)


def _release_target(target: str, rep: Dict[str, Any],
                    run: Callable[[Any, int], Dict[str, Any]],
                    command_for: Callable[[str], Any],
                    timeout: int) -> List[str]:
    """Release ONE target's dead owners, fail-closed, one call per owner.

    An errored probe returns a NOT touched line and issues no reconcile; an
    unreconcilable answer is reported UNVERIFIED rather than assumed
    released; a sparkrun refusal is reported as LEFT.
    """
    if rep["verdict"] == V_ERROR:
        return [f"{target}: NOT touched — probe failed ({rep['error']})"]
    lines: List[str] = []
    for stale in rep["stale"]:
        res = _normalize(run(command_for(str(stale["owner"])), timeout))
        data = _last_json(res["stdout"]) if res["ok"] else None
        if data is None:
            lines.append(f"{target}: owner {stale['owner']} "
                         f"({stale['resource']}) release UNVERIFIED — "
                         f"{(res['stderr'] or 'no answer').strip()[:120]}")
        elif data.get("released"):
            lines.append(f"{target}: released owner {stale['owner']} "
                         f"({stale['resource']}, pid {stale['pid']} dead)")
        else:
            lines.append(f"{target}: owner {stale['owner']} LEFT — "
                         f"sparkrun refused: {data.get('error')}")
    return lines
