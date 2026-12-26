"""Memory-env repair-on-check — the stream daemon ticks as ``memori_env`` (t_5c2b05c9).

Parent-card forensics (t_7a628dc5): a profile-scoped plugin auto-update
applied three plugin bumps back-to-back, each forcing one Hermes
``Venv.apply`` re-sync; the final selection was republished to the SHARED
``facts.json``. The hand-installed packages (memori/faiss/grpcio/pyfiglet,
and ``orchpad``) live outside ``Venv.expected_stamp``, so every rebuild
drops them silently — no receipt, no warning. Fleet-wide memory died for
hours while every stream said OK.

This stream closes that class: a periodic, cheap (two ``python -c
import`` subprocesses) probe of the env THE LAUNCHER ACTUALLY RUNS —
resolved through ``ensure_memori_sdk.environments``, the 1076
launcher-truth path, path-loaded from ``hscc-bootstrap`` exactly like
verify path-loads the payload manifest, never re-derived here. A missing
import is repaired inside the tick by the ONE named installer —
``ensure_memori_sdk.ensure(apply=True)``, whose five-package set has
included orchpad since 1105 (t_28e86fe7) — so the tick never runs a
second, per-package installer. Only a repair that FAILED to restore the
import turns the stream red and pages the operator — exactly ONCE per
breakage episode (an in-memory latch releases on recovery, mirroring the
wedge latches here; the alert itself is keyed in the durable alert feed,
so a daemon restart cannot double-page the same unrepaired breakage
either).

The uv arm: installs run through ``uv`` (the pip fallback is dead on a
uv-managed env, which ships without pip), so a repair needed while
``uv`` is not on the daemon's PATH can never succeed. That arm is
explicit rather than hopeful: no repair is attempted, the tick ends
``broken`` with a named reason, and the same once-per-episode alert
fires — never "ok", never a silent pass.

Postures, all stamped every tick, none of which ever raises:
  ok:True  status "ok"          — both imports answer
  ok:True  status "repaired"    — a missing import came back after repair
  ok:True  status "unresolved"  — no published launcher env on this host
  ok:True  status "unchecked"   — resolution itself failed (never a silent "ok")
  ok:False status "broken"      — stripped and the repair did not fix it
                                  (reason "uv-not-on-PATH" when uv itself
                                  is what is missing)
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable

from .daemon_ops import log  # stream_silence precedent: the daemon logger

STREAM = "memori_env"
CADENCE_S = 900  # mirrors daemon_ops.PERIODIC_INTERVALS["memori_env"]

#: The two imports that mean "memory works on this env". memori.embeddings
#: is the SDK's own embedding entry (the import bootstrap has always
#: probed); orchpad is the per-profile orchestrator plugin's import —
#: both are hand-installed, both are outside every rebuild's stamp.
REQUIRED_MODULES = ("memori.embeddings", "orchpad")

#: Durable dedupe key for the alert feed: while this episode's alert sits
#: un-acked, a same-signature post collapses to ``duplicate`` even across
#: a daemon restart (which loses the in-memory latch).
ALERT_KEY = "memori-env"

#: The one latch (in-memory, like every other latch in this package).
#: ``reset_memori_env_state()`` is the test seam.
_LATCH = {"alerted": False}


def reset_memori_env_state():
    """Clear the alert latch (test seam; a daemon restart also starts fresh)."""
    _LATCH["alerted"] = False


# ── production seams (every one injectable; tests inject fakes) ───────────


def _default_hermes_home() -> str:
    return os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")


def _bootstrap_dir() -> str:
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "hscc-bootstrap")


def _bootstrap_module(name: str):
    """Path-load one flat ``hscc-bootstrap`` module (the verify precedent:
    ``verify._load_default_payload``), with the bootstrap dir importable
    for the module's own sibling imports (ensure_orchpad imports
    install_orchpad; ensure_memori_sdk imports apply_patches inside
    ``_launched_agent_dir``). sys.path is restored on every exit.
    """
    py = os.path.join(_bootstrap_dir(), f"{name}.py")
    if not os.path.isfile(py):
        return None
    spec = importlib.util.spec_from_file_location(f"_memori_env_{name}", py)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    saved = list(sys.path)
    sys.path.insert(0, _bootstrap_dir())
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path[:] = saved
    return mod


def _call_with_bootstrap(mod, attr: str, *args, **kwargs):
    """Call ``mod.<attr>`` with the bootstrap dir importable (sibling
    imports inside the function bodies resolve at CALL time)."""
    saved = list(sys.path)
    sys.path.insert(0, _bootstrap_dir())
    try:
        return getattr(mod, attr)(*args, **kwargs)
    finally:
        sys.path[:] = saved


def _default_resolver(hermes_home: str):
    mod = _bootstrap_module("ensure_memori_sdk")
    if mod is None:
        return None  # no bootstrap in this tree: nothing can be claimed
    envs = _call_with_bootstrap(mod, "environments", Path(hermes_home))
    return [str(p) for p in envs]


def _default_probe(python: str, module: str) -> bool:
    """One import probe of the launcher's own interpreter. ``-I`` like
    bootstrap's own probe (isolated: no cwd/user-site on the answer).
    ``module`` is this module's constant, never caller text — no injection
    surface on the argv."""
    res = subprocess.run([str(python), "-I", "-c", f"import {module}"],
                         capture_output=True, text=True, timeout=120)  # noqa: S603
    return res.returncode == 0


def _default_repair(python: str, missing: list, hermes_home: str) -> None:
    """Run the ONE named installer the operator runs by hand. Since 1105
    (t_28e86fe7) ``ensure_memori_sdk`` owns the five-package ensure set,
    orchpad included — so this single call covers every missing
    combination and no second, per-package installer is ever run here.
    Report-and-repair is idempotent there, so an over-broad pass (the
    installer sweeps its own target list) is merely wasted cycles on the
    rare broken tick, never a risk."""
    mod = _bootstrap_module("ensure_memori_sdk")
    if mod is not None:
        _call_with_bootstrap(mod, "ensure", Path(hermes_home), apply=True)


def _default_uv_present() -> bool:
    """Is ``uv`` on the PATH this daemon sees? Installs run through it
    (``shutil.which``, the same lookup the installer itself does); a
    uv-managed env ships WITHOUT pip, so when this says no, no install
    can land from inside the daemon."""
    return shutil.which("uv") is not None


def _default_notify(title: str, body: str) -> None:
    from . import alerts
    alerts.post_alert(title, body, level="action", key=ALERT_KEY)


def _default_clear_alert() -> None:
    from . import alerts
    alerts.clear_key(ALERT_KEY)


# ── the tick ───────────────────────────────────────────────────────────────


def check_memori_env(hermes_home=None,
                     resolver: Callable | None = None,
                     probe: Callable | None = None,
                     repair: Callable | None = None,
                     notify: Callable | None = None,
                     clear_alert: Callable | None = None,
                     uv_present: Callable | None = None,
                     state_dir=None) -> bool:
    """One tick: resolve, probe, repair, alert-once-latch, stamp. Never raises."""
    from .state import now_iso, write_state

    hermes_home = hermes_home or _default_hermes_home()
    resolver = resolver or _default_resolver
    probe = probe or _default_probe
    repair = repair or _default_repair
    notify = notify or _default_notify
    clear_alert = clear_alert or _default_clear_alert
    uv_present = uv_present or _default_uv_present

    def stamp(**data):
        payload = {"last_check": now_iso()}
        payload.update(data)
        write_state(STREAM, payload, directory=state_dir)

    def probe_all(python, modules):
        missing = []
        for mod in modules:
            try:
                ok = probe(python, mod)
            except Exception:  # noqa: BLE001 — an interpreter that cannot
                ok = False     # answer the probe is one that cannot import
            if not ok:
                missing.append(mod)
        return missing

    try:
        envs = resolver(hermes_home)
    except Exception as e:  # noqa: BLE001
        log(f"memori_env: resolution failed ({e}) — unchecked", "WARN")
        stamp(ok=True, status="unchecked",
              message=f"launcher-env resolution failed: {e}")
        return True
    if envs is None:
        stamp(ok=True, status="unchecked",
              message="no hscc-bootstrap tree here — launcher env unchecked")
        return True
    if not envs:
        stamp(ok=True, status="unresolved",
              message="no published launcher env on this host — nothing to check")
        return True

    python = str(envs[0])
    missing = probe_all(python, REQUIRED_MODULES)
    repaired = False
    reason = None
    if missing:
        try:
            have_uv = bool(uv_present())
        except Exception:  # noqa: BLE001 — a broken uv-seam is no verdict;
            have_uv = True   # attempt the repair, which is itself guarded
        if not have_uv:
            # uv-missing arm: installs run through uv and the pip
            # fallback is dead on a uv-managed env (no pip), so a
            # repair attempted now could only fail — and pretend.
            # Do not attempt it: go straight to broken + the once
            # alert, with the reason named. Never "ok".
            reason = "uv-not-on-PATH"
            log(f"memori_env: {'/'.join(missing)} missing AND uv is not on "
                "this daemon's PATH — repair cannot run", "WARN")
        else:
            log(f"memori_env: {python} cannot import {'/'.join(missing)} — repairing")
            try:
                repair(python, list(missing), hermes_home)
            except Exception as e:  # noqa: BLE001 — a repair that explodes is just a repair that failed
                log(f"memori_env: repair raised ({e})", "WARN")
            still = probe_all(python, missing)
            if still:
                missing = still
            else:
                missing = []
                repaired = True

    if not missing:
        if _LATCH["alerted"]:
            _LATCH["alerted"] = False
            try:
                clear_alert()
            except Exception:  # noqa: BLE001 — a missed clear delays re-alert, never pages
                pass
            log(f"memori_env: {python} imports answer again — episode cleared")
        stamp(ok=True, status="repaired" if repaired else "ok",
              python=python,
              message="imports restored after repair" if repaired
              else "launcher env imports memori.embeddings + orchpad")
        return True

    # Broken AND the repair did not fix it: page exactly once per episode.
    alerted_now = False
    if not _LATCH["alerted"]:
        _LATCH["alerted"] = True
        alerted_now = True
        if reason:
            body = (
                f"The interpreter the launcher runs ({python}) cannot import "
                f"{'/'.join(missing)} and uv is not on the daemon's PATH, so "
                "no install can run from inside the daemon (the pip "
                "fallback is dead on a uv-managed env — it ships without "
                "pip). Put uv back on the daemon's PATH; the daemon then "
                "repairs the env itself within 15 min (this alert fires "
                "once per breakage, not per tick)."
            )
        else:
            body = (
                f"The interpreter the launcher runs ({python}) still cannot "
                f"import {'/'.join(missing)} after ensure_memori_sdk ran "
                "with --apply. Memory provider startup will fail on every "
                "session until the next 15-min tick repairs it — this "
                "alert fires once per breakage, not per tick."
            )
        try:
            notify(
                "HSCC memory env: launcher env still broken after repair",
                body,
            )
        except Exception:  # noqa: BLE001 — a dead notify path never un-latches
            pass
    if reason:
        msg = (f"{python} cannot import {'/'.join(missing)} — "
               f"{reason}, repair not attempted")
    else:
        msg = (f"{'/'.join(missing)} missing from {python} — "
               "repair did not restore it")
    stamp(ok=False, status="broken", python=python, missing=missing,
          alerted=alerted_now, message=msg,
          **({"reason": reason} if reason else {}))
    return False
