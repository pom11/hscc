"""project_watch.py — the nested-projects supervised tick (NESTED 11b 3+6).

Two cheap read-paths, one 60 s stream, ONE stamp at
``~/.hscc/state/project_watch.json`` (parsed by ``hscc verify`` — the
intervals file is the cadence's only source of truth):

  (point 3) ``gate_holds.hold_alerts`` — the 6 h gate-hold alert had NO
      caller outside tests. At most one alert pass per minute
      (:data:`HOLD_MIN_S`), the alert key makes repeats dedupe, and the
      gate re-ask (point 5) runs inside it: an alert fires only for a hold
      the GATE still confirms.
  (point 6) the flightdeck brief sweep — ``hscc project brief`` existed but
      nothing called it, while the design says a card entering an effort
      gets the comment. The SAME ``sweep_effort`` the CLI renders is
      called here, board-filtered by an event-watermark skip: a board
      whose cards have not changed since the last pass costs zero reads.

The tick NEVER raises — a stream that goes dark is indistinguishable from
one that died, so every fault is logged, named in the stamp, and the loop
carries on. Stamps on every path (unknown is a stamped verdict).
"""
from __future__ import annotations

import sys
import time
from typing import Callable, Optional

from . import state

STREAM = "project_watch"

# The reviewer's floor for the alert pass. The stream cadence (60) is the
# loop's SOT; this is the TICK's own guarantee that a faster caller (a
# manual invocation, a future event-driven poke) can never spam alerts.
HOLD_MIN_S = 60


# --------------------------------------------------------------------------- #
# Default passes (late-bound; the tick's injectable seams replace them)
# --------------------------------------------------------------------------- #

def _flightdeck():
    """Import flightdeck from its sibling subproject dir (the daemon owns
    no copy). RAISES ImportError if this checkout lacks hscc-project — the
    tick turns that into a NAMED, stamped fault."""
    from pathlib import Path                                        # noqa: PLC0415
    root = Path(__file__).resolve().parent.parent / "hscc-project"
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    import flightdeck.commands.brief as brief_cmd                   # noqa: PLC0415
    return brief_cmd


def _default_hold_pass(now):
    from . import gate_holds                                        # noqa: PLC0415
    return len(gate_holds.hold_alerts(now=now))


def _default_brief_pass(state_seen):
    """One brief sweep across every BRIEFED effort, skipping unchanged
    boards. ``state_seen`` is the prior ``{board: watermark}`` map; returns
    ``(summary, new_watermarks)``."""
    brief_cmd = _flightdeck()
    from flightdeck.core import kanban, registry, tree              # noqa: PLC0415

    projects = registry.load_registry(None)
    names = [p.name for p in projects]
    path = tree.resolve_tree_path(None)
    t = tree.load_tree(str(path), registry_names=names)
    if t is None:
        return "no tree — no efforts", state_seen
    efforts = [n.name for n in t.nodes
               if getattr(n, "kind", None) == "effort" and n.brief]
    if not efforts:
        return "no briefed efforts", state_seen
    boards = sorted({str(p.board) for p in projects if p.board})
    marks = kanban.list_board_watermarks(boards=boards)
    changed = sorted(b for b, m in marks.items() if state_seen.get(b) != m)
    if not changed:
        return "no board changed", marks
    posted = 0
    for name in efforts:
        doc = brief_cmd.sweep_effort(name, boards=set(changed))
        posted += sum(1 for r in doc["rows"] if r["verdict"] == "posted")
    return f"{posted} posted", marks


# --------------------------------------------------------------------------- #
# The tick
# --------------------------------------------------------------------------- #

def project_watch_tick(now: Optional[float] = None,
                       hold_fn: Optional[Callable] = None,
                       brief_fn: Optional[Callable] = None,
                       log_fn: Optional[Callable[[str], None]] = None,
                       sleep_fn: Optional[Callable[[float], None]] = None
                       ) -> dict:
    """ONE pass of the nested-projects watch. NEVER raises.

    ``hold_fn(now)``  -> n alerts offered (default gate_holds.hold_alerts),
    throttled to :data:`HOLD_MIN_S` against the previous stamp.
    ``brief_fn(seen)`` -> ``(summary, watermarks)`` (default the flightdeck
    sweep); its board map is carried stamp-to-stamp as the change skip.

    ``sleep_fn`` is the supervised-periodic idiom's no-op in tests; the
    function is a single tick, and the loop calls it once per interval.
    Returns the stamp.
    """
    if now is None:
        now = time.time()
    if log_fn is None:
        def log_fn(msg):                                    # noqa: D103
            print(f"[project_watch] {msg}", file=sys.stderr)
    prev = state.read_state(STREAM) or {}
    stamp = {"ok": True, "last_check": now}
    faults = []

    # -- point 3: the 6h hold alert, at most once a minute ---------------- #
    if hold_fn is None and now - float(prev.get("last_hold", 0.0)) < HOLD_MIN_S:
        stamp["holds"] = "throttled"
        # carry the OLD last_hold: the stamp is a fresh file each tick, and
        # dropping the key would un-gate the very next tick.
        stamp["last_hold"] = prev.get("last_hold", 0.0)
    else:
        try:
            fn = hold_fn or _default_hold_pass
            stamp["holds"] = fn(now)
            stamp["last_hold"] = now
        except Exception as exc:                              # noqa: BLE001
            faults.append(f"hold pass: {type(exc).__name__}: {exc}")
            log_fn(f"hold pass fault: {type(exc).__name__}: {exc}")

    # -- point 6: the brief sweep, cheap-skipping unchanged boards -------- #
    try:
        if brief_fn is not None:
            summary, marks = brief_fn(prev.get("watermarks") or {})
        else:
            summary, marks = _default_brief_pass(prev.get("watermarks") or {})
        stamp["briefs"] = summary
        stamp["watermarks"] = marks
    except Exception as exc:                                  # noqa: BLE001
        # Keep the OLD watermarks: a failed pass must not silently mark
        # boards as seen, or their cards wait a full next change.
        faults.append(f"brief pass: {type(exc).__name__}: {exc}")
        log_fn(f"brief pass fault: {type(exc).__name__}: {exc}")
        stamp["briefs"] = "FAILED"
        stamp["watermarks"] = prev.get("watermarks") or {}

    if faults:
        stamp["ok"] = False
        stamp["faults"] = faults
    state.write_state(STREAM, stamp)
    return stamp


def check_project_watch() -> bool:
    """The stream body (the loop calls ONE check fn per tick at
    PERIODIC_INTERVALS cadence). True = a clean stamp; the tick swallows
    its own faults into the stamp, so a raise here is a bug — this wrapper
    is the belt-and-braces every stream keeps."""
    try:
        return bool(project_watch_tick().get("ok"))
    except Exception:                                           # noqa: BLE001
        return False
