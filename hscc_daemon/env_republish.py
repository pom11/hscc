"""``env_republish`` — alert once when the SHARED managed env selection moves (t_2ce24614 C3).

The 2026-12-25 incident (parent t_7a628dc5): an unattended plugin auto-apply re-synced the
managed env three times in 31 s and republished the selection in the shared ``facts.json``;
the manually-installed memori package set (memori/faiss/grpcio/pyfiglet/orchpad) was silently
dropped, and the next gateway restart moved the whole fleet onto the memory-dead env. C2
(hermes) made the unattended apply default-off; C1 (verdict, docs/design/…resync-carry-verdict)
records why the packages cannot ride a generation. Neither can stop a SUPERVISED apply or a
manual re-sync from landing on a memory-dead env — that gap is this stream: every managed-env
selection move becomes visible the moment the daemon sees it.

The law: when the selected generation changes between ticks, publish ONE named alert —
old -> new env id, when the selection was published (facts.json mtime — the plugin apply/sync
that moved it is attributable from the gateway log at that timestamp), and whether the
package set survives in the NEW env (``import memori.embeddings`` + ``import orchpad``, the
two witnesses of the five). The repair lane (ensure_memori_sdk --apply, card t_5c2b05c9)
consumes exactly that alert: a DEAD verdict names the heal — the daemon's own memori_env
stream re-installs the named set within 15 min, and the manual command sits beside it.

Scope discipline (deliberate, per C1):
* Selection is READ, never written — this stream cannot move anything.
* ``installs/<key>`` is resolved through the runtime checkout path (``install_key`` is
  sha256(resolved path)[:16], pm/environments.py:21 at 5abc6e4a311), NOT by scanning mtimes:
  the runtime root is the one fact HSCC already owns (doctor_hermes_runtime._resolve_runtime_root).
* One alert per observed transition, keyed by (old, new) and persisted — a DEAD probe every
  60 s must not nag; a NEW transition always alerts even if the old one was never healed.
* Reads only, and every path stamps ``state/env_republish.json`` (the per-stream rule verify
  enforces). The tick never raises. A fault stamp CARRIES the last known ``env``/alert state
  (t_fefd4bdb): a brief unreadable window must not re-baseline and silence the next move.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

LOG = logging.getLogger(__name__)

STREAM_NAME = "env_republish"
ALERT_TITLE = "HSCC Managed-Env Republish"

# The survivors' witnesses. memori.embeddings is the full SDK leg (pulls grpcio/faiss in);
# orchpad is the fleet's own package. Same probe program as
# hscc-bootstrap/doctor_hermes_runtime.MEMORI_PROBE — kept as a literal here because the
# daemon must not import the bootstrap tree; the shared-derivation rule applies to verdicts,
# and if this program ever changes, the doctor row and this alert change together.
PROBE_PROGRAMS = (("memori", "import memori.embeddings"), ("orchpad", "import orchpad"))

# Alert cooldown for a still-DEAD selection whose transition was already alerted (s). A
# DEAD env is one repair away, not an every-minute problem; 6 h of silence is enough to
# decide, and a NEW transition is never throttled.
REALERT_COOLDOWN_S = 6 * 3600.0


def _default_hermes_home() -> Path:
    """One derivation, same rule as ensure_memori_sdk / doctor_hermes_runtime."""
    return Path(os.path.expanduser(os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")))


def install_key(project_root: Path) -> str:
    """Hermes' install directory name for a checkout — pm/environments.py:21-23, mirrored."""
    canonical = str(Path(project_root).resolve())
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def live_selection(hermes_home: Path) -> dict:
    """The selected generation of the runtime install: ``{env, stamp, installed, published_at}``.

    ``env`` is the fact Hermes publishes (``packages.venv.environment`` — an
    ``.../environments/<gen>/venv`` path); ``published_at`` is the facts.json mtime, the
    timestamp that ties the move to whatever ran (gateway log / plugin check receipt).
    Raises the caller-facing contract: FileNotFoundError / ValueError when the runtime
    install or its venv record cannot be read — the tick turns that into a named
    degraded stamp, never a silent "nothing changed".
    """
    runtime_root = Path(hermes_home) / "hermes-agent"
    facts = Path(hermes_home) / "installs" / install_key(runtime_root) / "facts.json"
    data = json.loads(facts.read_text(encoding="utf-8"))
    rec = (data.get("packages") or {}).get("venv")
    env = isinstance(rec, dict) and rec.get("environment")
    if not env:
        raise ValueError(f"{facts}: no packages.venv.environment record")
    mtime = facts.stat().st_mtime
    return {"env": str(env), "stamp": str(rec.get("stamp") or ""),
            "installed": str(Path(env) / "bin" / "python"),
            "published_at": datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(timespec="seconds")}


def probe_env(python_path: str, run) -> dict:
    """``{label: "ok"|"dead"}`` for the package set in one interpreter. Never raises."""
    out = {}
    for label, program in PROBE_PROGRAMS:
        try:
            rc = run([python_path, "-c", program]).returncode
            out[label] = "ok" if rc == 0 else "dead"
        except Exception:  # health: allow BLE001 -- any interpreter failure IS 'dead' here
            out[label] = "dead"
    return out


def _transition_key(old_env: str, new_env: str) -> str:
    return f"{old_env} -> {new_env}"


def _alert_body(old_env: str, new: dict, probe: dict) -> str:
    survival = ", ".join(f"{label}={verdict}" for label, verdict in probe.items())
    dead = sorted(label for label, verdict in probe.items() if verdict == "dead")
    lines = [
        f"Managed env republished: {os.path.basename(str(Path(old_env).parent))} -> "
        f"{os.path.basename(str(Path(new['env']).parent))}",
        f"published {new['published_at']} (gateway log at that timestamp names the apply)",
        f"package set in new env: {survival}",
    ]
    if dead:
        lines.append("HEAL: automatic — the memori_env stream repairs the "
                     "named set in the new env within 15 min (repair lane "
                     "t_5c2b05c9); manual: hscc-bootstrap/"
                     "ensure_memori_sdk.py --apply")
    return " | ".join(lines)


def tick(hermes_home=None, notify=None, run=None, hscc_dir=None, now=None) -> dict:
    """One stream tick. Returns the stamp data (also written via state.write_state).

    Seam defaults are the live runtime; every test entry point is injectable:
    ``hermes_home=`` roots BOTH the runtime checkout and the installs tree (one root per
    call), ``notify=``/``run=`` replace the alert and the probe subprocess, ``hscc_dir=``
    is ONLY accepted to keep the signature uniform with other stream ticks — the stamp
    itself writes through ``state.write_state`` (the funnel owns suppression).
    """
    import time as _time

    from . import state as _state

    now = _time.time() if now is None else float(now)
    home = Path(hermes_home) if hermes_home is not None else _default_hermes_home()

    def stamp(payload):
        payload = {"stream_ok": True, **payload}
        _state.write_state(STREAM_NAME, payload, directory=hscc_dir and os.path.join(hscc_dir, "state"))
        return payload

    try:
        cur = live_selection(home)
    except Exception as exc:  # health: allow BLE001 -- an unreadable selection is a NAMED fault, not a silence
        LOG.warning("env-republish: selection unreadable: %s", exc)
        # Carry the state THROUGH the fault (t_fefd4bdb): a re-sync that briefly
        # leaves facts.json unreadable must not wipe the baseline — the move
        # that lands during the fault window still has to compare against the
        # last known env, or it re-baselines into silence.
        prev = _state.read_state(STREAM_NAME) or {}
        carried = {k: prev[k] for k in
                   ("env", "stamp", "alerted_transition", "alerted_ts")
                   if prev.get(k) is not None}
        return stamp({"stream_ok": False, "fault": f"selection unreadable: {exc}",
                      **carried})

    prev = _state.read_state(STREAM_NAME) or {}
    prev_env = prev.get("env")
    prev_alerted = prev.get("alerted_transition")
    prev_alerted_ts = prev.get("alerted_ts") or 0.0

    if not prev_env:
        # Baseline (daemon start / first-ever stamp): nothing to compare against.
        return stamp({"env": cur["env"], "stamp": cur["stamp"],
                      "published_at": cur["published_at"]})

    if prev_env == cur["env"]:
        return stamp({"env": cur["env"], "stamp": cur["stamp"],
                      "published_at": cur["published_at"],
                      "alerted_transition": prev_alerted, "alerted_ts": prev_alerted_ts})

    # --- selection MOVED: one named alert per transition ---
    probe = probe_env(cur["installed"], run if run is not None else _default_run)
    key = _transition_key(prev_env, cur["env"])
    throttled = (prev_alerted == key and (now - float(prev_alerted_ts)) < REALERT_COOLDOWN_S)
    if not throttled:
        body = _alert_body(prev_env, cur, probe)
        _publish_alert(body, notify=notify)
    return stamp({"env": cur["env"], "stamp": cur["stamp"], "published_at": cur["published_at"],
                  "changed_from": prev_env, "probe": probe,
                  "alerted_transition": None if throttled else key,
                  "alerted_ts": None if throttled else now})


def _default_run(argv):
    return subprocess.run(argv, capture_output=True, timeout=60, text=True)  # noqa: S603


def _publish_alert(body: str, notify=None) -> None:
    """ONE named alert: daemon-log ERROR + desktop notification + events.jsonl row.

    Fail-open by design: an unreachable notification surface must not swallow the
    log ERROR (the parent incident proved the log was the only reliable witness —
    and this line is greppable by name from there).
    """
    LOG.error("%s: %s", ALERT_TITLE, body)
    try:
        from .daemon_ops import log
        log(f"{ALERT_TITLE}: {body}", "ERROR")
    except Exception:  # health: allow BLE001 -- stream logging is best-effort over the plain LOG above
        pass
    notify = notify or _default_notify
    try:
        notify(ALERT_TITLE, body)
    except Exception:  # health: allow BLE001 -- the log already carries the alert
        pass
    try:
        from .desktop import emit_event
        emit_event("env_republish", {"alert": ALERT_TITLE, "detail": body}, severity="error")
    except Exception:  # health: allow BLE001 -- events row is corroborative, never load-bearing
        pass


def _default_notify(title: str, body: str) -> None:
    from .desktop import send_macos_notification
    send_macos_notification(title, body)


def check_env_republish() -> bool:
    """The daemon's ``env_republish`` stream check (PERIODIC_INTERVALS body). Never raises."""
    try:
        return bool(tick().get("stream_ok"))
    except Exception as exc:  # pragma: no cover — tick swallows internally
        LOG.exception("env-republish: stream check raised")
        try:
            from .daemon_ops import log
            log(f"env-republish check error: {exc}", "ERROR")
        except Exception:
            pass
        return False
