"""Guard the node clock source on every cluster node (node-recovery layer).

Context: on GB10 Sparks a kernel write to the hardware clock (RTC) may hang the
power controller, and the node comes back with its GPU stuck at 500-850 MHz
(never recovers without a power cycle). NVIDIA has not published the cause, so
the layer applies ONLY where the defect class is observed: a node whose GPU
name (``nvidia-smi``) contains ``GB10``. hscc is public and other users run
other machines — any other GPU name, or no GPU name at all, reports
``not needed`` and is left completely untouched (the gate runs before the
first write step in every mutating mode, so it is not a client-side
convention). The one thing that writes the RTC on a stock Ubuntu node is an
*enabled* ``rtcsync`` directive in the chrony config (and a timesyncd that
keeps a rival claim on the clock). On a GB10 node this layer keeps the clock
source deterministic: **chrony owns system time, timesyncd is masked, and
rtcsync stays commented out** so nothing ever pushes the system clock back
into the hardware clock.

What "guarded" means (the one read-back predicate, shared by the installer and
the doctor):

  * ``chronyd`` is installed and the ``chrony`` unit is enabled AND active;
  * ``systemd-timesyncd`` is ``masked`` (or at worst ``disabled``/absent) and
    NOT active — a masked unit cannot be re-activated by D-Bus auto-activation,
    which is exactly how a "disabled" timesyncd comes back on its own;
  * NO active ``rtcsync`` directive survives anywhere in the effective chrony
    config (main conf + ``conf.d`` drop-ins). "Commented out" is the state;
    the check is a scan, so a config that was fixed by hand scans clean.

Idempotency is the point: every node in this fleet was already guarded by hand
(chrony running, timesyncd masked, rtcsync commented), so detection is a
scan-based verdict, NOT a byte-compare against our own files — an
already-guarded node is a clean no-op with zero writes and zero ``systemctl``
mutations. The managed drop-in
(``/etc/chrony/conf.d/99-hscc-clock-guard.conf``) is written only when this
layer actually has to change something: it carries the deliberate
``# rtcsync`` (commented, with the reason) as a durable, managed record of
the opt-out, so a future package refresh that re-uncomments the distro line
still leaves the intent visible next to ours.

Default is a read-only plan: ``--dry-run`` (the default) prints the planned
actions per node and writes nothing; only ``--apply`` touches a node.
Rollback is explicit and documented:

    python3 install_node_clock_guard.py --uninstall --apply --hosts <node>

removes our drop-in, unmasks + re-enables ``systemd-timesyncd`` and disables
``chrony`` (package removal is beyond a rollback's remit). rtcsync comment
lines are LEFT commented on rollback — a stopped chrony never reads them, and
un-commenting a defect switch nobody asked to re-arm is not a rollback.

Root: privileged steps use ``sudo -n`` (the install_autoreboot idiom — a
password prompt would hang the ssh session). A refused ``sudo -n`` fails THAT
node with a message saying so; it never reads as guarded.

Opt-out: ``~/.hscc/cluster.json`` -> ``{"node_recovery": {"clock_guard":
false}}`` (default on). Turning it off does NOT undo an applied guard — undo
is ``--uninstall``, the same rule the sibling layers follow.

Transport: the sparkrun bridge only (``install_notifier_mask._default_ssh`` →
clusterlib → sparkrun_bridge). No hand-rolled ssh; tests inject the ``ssh_cmd``
seam and never contact a node.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from typing import Any, Callable, Dict, List, Optional

# The in-suite fence is ONE predicate, shared with the row registry: see
# ``doctor_rows.under_pytest`` for why the module-local test is not enough.
import doctor_rows  # flat sibling, next to this module (hscc-bootstrap/)

CHRONY_UNIT = "chrony"                       # Debian/Ubuntu unit name
TIMESYNCD_UNIT = "systemd-timesyncd"
MAIN_CONF = "/etc/chrony/chrony.conf"        # Debian/Ubuntu path
CONF_D = "/etc/chrony/conf.d"
DROPIN_NAME = "99-hscc-clock-guard.conf"
DROPIN_PATH = f"{CONF_D}/{DROPIN_NAME}"

#: An rtcsync directive is "active" when a line starts (modulo indent) with the
#: bare word — comments, indented comments and ``# rtcsync`` all scan clean.
RTCSYNC_RE = r"^[[:space:]]*rtcsync([[:space:]]|$)"

#: timesyncd states that count as "this node is not letting timesyncd own the
#: clock". ``not-found`` is the honest state on an image without the package.
TIMESYNCD_OK_STATES = frozenset({"masked", "disabled", "not-found"})

NODE_RECOVERY_KEY = "node_recovery"
GUARD_SUBKEY = "clock_guard"

OK_APPLIED = "applied"
OK_UNCHANGED = "unchanged"
OK_NOT_NEEDED = "not_needed"      # GPU name has no GB10 — the defect class is absent
SKIP_DISABLED = "skipped_disabled"
ERROR = "error"
GUARDED_OUTCOMES = frozenset({OK_APPLIED, OK_UNCHANGED})
#: outcomes that leave a fleet pass green: guarded nodes AND nodes the layer
#: deliberately does not apply to (not_needed is an answer, never a failure).
SATISFIED_OUTCOMES = GUARDED_OUTCOMES | {OK_NOT_NEEDED}

Runners = Callable[[str, int], Dict[str, Any]]


# ── config ──────────────────────────────────────────────────────────────────

def hscc_dir() -> str:
    return os.environ.get("HSCC_DIR") or os.path.expanduser("~/.hscc")


def cluster_config_path() -> str:
    return os.path.join(hscc_dir(), "cluster.json")


def guard_config(path: Optional[str] = None) -> Dict[str, Any]:
    """Read ``node_recovery.clock_guard``.

    Returns ``{"enabled": bool, "config_error": str}``. Absent block/key →
    enabled. ``false`` → disabled. Anything else keeps the default and is
    named, because a silently-ignored setting looks exactly like a working
    one.
    """
    out: Dict[str, Any] = {"enabled": True, "config_error": ""}
    target = path or cluster_config_path()
    try:
        with open(target) as fh:
            cfg = json.load(fh)
    except FileNotFoundError:
        return out
    except (json.JSONDecodeError, OSError) as e:
        out["config_error"] = (f"could not read {target} ({e.__class__.__name__}: {e}) "
                               f"— the guard stays on by default")
        return out
    block = cfg.get(NODE_RECOVERY_KEY) if isinstance(cfg, dict) else None
    if not isinstance(block, dict) or GUARD_SUBKEY not in block:
        return out
    val = block[GUARD_SUBKEY]
    if val is False:
        out["enabled"] = False
    elif val is not True:
        out["config_error"] = (f"{NODE_RECOVERY_KEY}.{GUARD_SUBKEY}={val!r} is not a "
                               f"boolean — kept the guard ON (default)")
    return out


# ── the managed drop-in + node-side script ──────────────────────────────────

def dropin_text() -> str:
    """The exact drop-in content (byte-compared on the node).

    Every directive line is a comment: the file exists to STATE the opt-out,
    never to enable a directive. chrony parses comment-only files happily.
    """
    return (
        "# GENERATED by hscc-bootstrap/install_node_clock_guard.py — edit the module, not this file.\n"
        "# rtcsync is OFF ON PURPOSE on this machine. On GB10 a kernel write to\n"
        "# the hardware clock may hang the power controller and leave the GPU\n"
        "# stuck at 500-850 MHz. Do not re-enable rtcsync in ANY chrony conf on\n"
        "# this node — this layer re-comments active occurrences every bootstrap.\n"
        "# (system time stays corrected by chrony; only the RTC write-back is off.)\n"
        "# rtcsync\n"
    )


# Contract: stdout lines are `HSCC_<KEY>: value`; the LAST line is always
# `HSCC_RC: <n>` (our code). A missing HSCC_RC means the script died — a fault.
# ${UNIT_TS}/${UNIT_CH} are shell-expanded so the "Failed to ... not-found"
# chatter of older systemd stays out of the emitted values.
_SCRIPT = r"""#!/usr/bin/env bash
set -u
MODE="__MODE__"
UNIT_CH="__CHRONY_UNIT__"
UNIT_TS="__TIMESYNCD_UNIT__"
MAIN_CONF="__MAIN_CONF__"
CONF_D="__CONF_D__"
DROPIN_PATH="__DROPIN_PATH__"
RTCSYNC_RE="__RTCSYNC_RE__"
say() { printf '%s\n' "$1"; }
fail() { say "HSCC_MSG: $2"; say "HSCC_RC: $1"; exit "$1"; }

# The GB10 gate. hscc is public and other users run other machines: this whole
# layer exists for the GB10 RTC defect class, so a node whose GPU name has no
# GB10 (or has no nvidia-smi at all) is NOT the affected hardware — it reports
# not-needed and NOTHING below the gate ever runs on it. The check is
# read-only (nvidia-smi query); an absent nvidia-smi is simply "no GB10".
GPU_NAMES=$(nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null || true)
gb10() { case "$GPU_NAMES" in *GB10*) return 0 ;; *) return 1 ;; esac; }

is_enabled() { systemctl is-enabled "$1" 2>/dev/null || true; }
is_active()  { systemctl is-active  "$1" 2>/dev/null || true; }

# count active rtcsync directives across the effective conf files
count_rtcsync() {
  local n=0 f
  for f in "$MAIN_CONF" "$CONF_D"/*.conf; do
    [ -f "$f" ] || continue
    local c
    c=$(grep -Ec "$RTCSYNC_RE" "$f" 2>/dev/null || true)
    n=$((n + ${c:-0}))
  done
  say "$n"
}

dropin_want() { printf '%s' "__DROPIN_B64__" | base64 -d; }

emit_state() {
  say "HSCC_GPU_NAME: ${GPU_NAMES%%$'\n'*}"
  if gb10; then say "HSCC_GB10: 1"; else say "HSCC_GB10: 0"; fi
  say "HSCC_CHRONYD: $(command -v chronyd || true)"
  say "HSCC_CHRONY_ENABLED: $(is_enabled "$UNIT_CH")"
  say "HSCC_CHRONY_ACTIVE: $(is_active "$UNIT_CH")"
  say "HSCC_TIMESYNCD_ENABLED: $(is_enabled "$UNIT_TS")"
  say "HSCC_TIMESYNCD_ACTIVE: $(is_active "$UNIT_TS")"
  if [ -f "$DROPIN_PATH" ]; then
    say "HSCC_DROPIN_PRESENT: 1"
    if [ "$(cat "$DROPIN_PATH")" = "$(dropin_want)" ]; then
      say "HSCC_DROPIN_MATCH: 1"
    else
      say "HSCC_DROPIN_MATCH: 0"
    fi
  else
    say "HSCC_DROPIN_PRESENT: 0"
    say "HSCC_DROPIN_MATCH: 0"
  fi
  say "HSCC_RTCSYNC_ACTIVE: $(count_rtcsync)"
}

write_dropin() {
  WANT=$(dropin_want)
  if [ -f "$DROPIN_PATH" ] && [ "$(cat "$DROPIN_PATH")" = "$WANT" ]; then
    return 1   # already ours, byte for byte — no write
  fi
  TMP=$(mktemp /tmp/hscc-clock-guard.XXXXXX) || fail 4 "mktemp failed"
  printf '%s\n' "$WANT" > "$TMP"
  OUT=$(sudo -n mkdir -p "$CONF_D" 2>&1) || { rm -f "$TMP"; fail 5 "sudo -n mkdir refused: $OUT"; }
  OUT=$(sudo -n install -m 0644 -o root -g root "$TMP" "${DROPIN_PATH}.hscc-new" 2>&1) \
    || { rm -f "$TMP"; fail 5 "sudo -n install refused: $OUT"; }
  rm -f "$TMP"
  OUT=$(sudo -n mv -f "${DROPIN_PATH}.hscc-new" "$DROPIN_PATH" 2>&1) \
    || fail 5 "sudo -n mv refused: $OUT"
  return 0
}

case "$MODE" in
  state) emit_state; say "HSCC_RC: 0"; exit 0 ;;
  install)
    # The gate FIRST — on a non-GB10 node this mode is a clean exit: no apt,
    # no systemctl, no writes, not even the early scan.
    if ! gb10; then
      say "HSCC_ACTION: not-needed"
      emit_state; say "HSCC_RC: 0"; exit 0
    fi
    # Early scan — the no-op path. Everything below only runs for a node that
    # genuinely needs changing, so a node guarded BY HAND (chrony running,
    # timesyncd masked, rtcsync commented, but no managed drop-in of ours)
    # exits here with ZERO writes and zero mutations. The managed drop-in is
    # thus a marker that this layer CHANGED something; the durable guarantee
    # against a package refresh re-un-commenting rtcsync is this scan itself,
    # which every bootstrap runs.
    if command -v chronyd >/dev/null 2>&1; then HASD=1; else HASD=; fi
    TS_EN0=$(is_enabled "$UNIT_TS")
    if [ -n "$HASD" ] \
       && { [ "$TS_EN0" = "masked" ] || [ "$TS_EN0" = "not-found" ]; } \
       && [ "$(count_rtcsync)" -eq 0 ] \
       && [ "$(is_enabled "$UNIT_CH")" = "enabled" ] \
       && [ "$(is_active "$UNIT_CH")" = "active" ]; then
      say "HSCC_ACTION: unchanged"
      emit_state; say "HSCC_RC: 0"; exit 0
    fi
    ACTIONS=""
    CFG_CHANGED=0
    # 1. the time source itself
    if [ -z "$HASD" ]; then
      OUT=$(sudo -n env DEBIAN_FRONTEND=noninteractive apt-get install -y chrony 2>&1) \
        || fail 7 "apt-get install chrony failed: $OUT"
      ACTIONS="$ACTIONS install-chrony"
    fi
    # 2. timesyncd off, and MASKED — a merely-disabled timesyncd is
    #    D-Bus-activatable, which is how it reappears behind chrony's back.
    TS_EN=$(is_enabled "$UNIT_TS")
    if [ "$TS_EN" != "masked" ] && [ "$TS_EN" != "not-found" ]; then
      sudo -n systemctl disable --now "$UNIT_TS" >/dev/null 2>&1 || true
      OUT=$(sudo -n systemctl mask "$UNIT_TS" 2>&1) || fail 5 "sudo -n mask refused: $OUT"
      ACTIONS="$ACTIONS mask-timesyncd"
    fi
    # 3. the managed record of the rtcsync opt-out (byte-kept once written)
    if write_dropin; then
      ACTIONS="$ACTIONS write-dropin"; CFG_CHANGED=1
    fi
    # 4. any ACTIVE rtcsync directive that survived, wherever it lives
    N=$(count_rtcsync)
    if [ "$N" -gt 0 ]; then
      for f in "$MAIN_CONF" "$CONF_D"/*.conf; do
        [ -f "$f" ] || continue
        grep -Eq "$RTCSYNC_RE" "$f" 2>/dev/null || continue
        OUT=$(sudo -n sed -i.hscgbak -E "s/^([[:space:]]*)rtcsync/\1# rtcsync (hscc-clock-guard: off on purpose on GB10)/" "$f" 2>&1) \
          || fail 5 "sudo -n sed refused on $f: $OUT"
      done
      ACTIONS="$ACTIONS comment-rtcsync($N)"; CFG_CHANGED=1
    fi
    # 5. chrony enabled, running, and re-reading changed config
    if [ "$(is_enabled "$UNIT_CH")" != "enabled" ]; then
      OUT=$(sudo -n systemctl enable "$UNIT_CH" 2>&1) || fail 6 "enable chrony failed: $OUT"
      ACTIONS="$ACTIONS enable-chrony"
    fi
    if [ "$(is_active "$UNIT_CH")" != "active" ]; then
      OUT=$(sudo -n systemctl start "$UNIT_CH" 2>&1) || fail 6 "start chrony failed: $OUT"
      ACTIONS="$ACTIONS start-chrony"
    elif [ "$CFG_CHANGED" -eq 1 ]; then
      OUT=$(sudo -n systemctl restart "$UNIT_CH" 2>&1) || fail 6 "restart chrony failed: $OUT"
      ACTIONS="$ACTIONS restart-chrony"
    fi
    if [ -z "$ACTIONS" ]; then
      say "HSCC_ACTION: unchanged"
    else
      say "HSCC_ACTION: applied"
      say "HSCC_ACTIONS:${ACTIONS# }"
    fi
    emit_state; say "HSCC_RC: 0"; exit 0 ;;
  uninstall)
    # Same gate: a non-GB10 node never had this layer applied, so a rollback
    # there would UNMASK timesyncd on a machine we never touched. not-needed.
    if ! gb10; then
      say "HSCC_ACTION: not-needed"
      emit_state; say "HSCC_RC: 0"; exit 0
    fi
    # Documented rollback: our drop-in goes, timesyncd returns, chrony stops.
    # The package stays; rtcsync comment lines STAY commented (a stopped
    # chrony never reads them, and re-arming a defect switch is not a rollback).
    ACTIONS=""
    if [ -f "$DROPIN_PATH" ]; then
      OUT=$(sudo -n rm -f "$DROPIN_PATH" 2>&1) || fail 5 "sudo -n rm refused: $OUT"
      ACTIONS="$ACTIONS remove-dropin"
    fi
    OUT=$(sudo -n systemctl unmask "$UNIT_TS" 2>&1) || fail 5 "sudo -n unmask refused: $OUT"
    # enable/start only where the unit actually exists — an absent package is
    # nothing-to-restore, not a rollback failure.
    if systemctl cat "$UNIT_TS" >/dev/null 2>&1; then
      OUT=$(sudo -n systemctl enable --now "$UNIT_TS" 2>&1) || fail 6 "enable timesyncd failed: $OUT"
      say "HSCC_NOTE: timesyncd restored"
    else
      say "HSCC_NOTE: $UNIT_TS unit not present — nothing to restore"
    fi
    if systemctl cat "$UNIT_CH" >/dev/null 2>&1; then
      OUT=$(sudo -n systemctl disable --now "$UNIT_CH" 2>&1) || fail 6 "disable chrony failed: $OUT"
    fi
    say "HSCC_ACTION: rolled-back${ACTIONS:+ ($ACTIONS)}"
    emit_state; say "HSCC_RC: 0"; exit 0 ;;
  *) fail 2 "unknown mode '$MODE'" ;;
esac
"""


def install_script(mode: str, *, main_conf: str = MAIN_CONF, conf_d: str = CONF_D,
                   dropin_path: str = DROPIN_PATH) -> str:
    """Node-side bash for *mode*. The paths are a test seam only (the
    bash-backed tests point them into a sandbox); production uses the
    defaults, which the doctor shares."""
    if mode not in ("state", "install", "uninstall"):
        raise ValueError(f"unknown mode {mode!r}")
    dropin_b64 = base64.b64encode(dropin_text().rstrip("\n").encode()).decode()
    return (_SCRIPT.replace("__MODE__", mode)
            .replace("__CHRONY_UNIT__", CHRONY_UNIT)
            .replace("__TIMESYNCD_UNIT__", TIMESYNCD_UNIT)
            .replace("__MAIN_CONF__", main_conf)
            .replace("__CONF_D__", conf_d)
            .replace("__DROPIN_PATH__", dropin_path)
            .replace("__DROPIN_B64__", dropin_b64)
            .replace("__RTCSYNC_RE__", RTCSYNC_RE))


def command_for(mode: str) -> str:
    """The remote command: the script base64'd and piped to bash (byte-exact)."""
    b64 = base64.b64encode(install_script(mode).encode()).decode()
    return f"printf '%s' '{b64}' | base64 -d | bash -s"


# ── parsing + verdicts ──────────────────────────────────────────────────────

def _hscc_lines(stdout: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for line in (stdout or "").splitlines():
        if line.startswith("HSCC_") and ":" in line:
            key, _, val = line.partition(":")
            out[key.strip()] = val.strip()
    return out


def _state_from(lines: Dict[str, str]) -> Dict[str, Any]:
    raw = lines.get("HSCC_RTCSYNC_ACTIVE", "")
    return {
        "gpu_name": lines.get("HSCC_GPU_NAME", ""),
        # True/False = the node script answered the gate; None = it never did,
        # which is an unreadable node, never a silent "not needed".
        "gb10": {"1": True, "0": False}.get(lines.get("HSCC_GB10", "")),
        "chronyd_path": lines.get("HSCC_CHRONYD", ""),
        "chrony_enabled": lines.get("HSCC_CHRONY_ENABLED", ""),
        "chrony_active": lines.get("HSCC_CHRONY_ACTIVE", ""),
        "timesyncd_enabled": lines.get("HSCC_TIMESYNCD_ENABLED", ""),
        "timesyncd_active": lines.get("HSCC_TIMESYNCD_ACTIVE", ""),
        "dropin_present": lines.get("HSCC_DROPIN_PRESENT") == "1",
        "dropin_match": lines.get("HSCC_DROPIN_MATCH") == "1",
        "rtcsync_active": int(raw) if raw.isdigit() else None,
    }


def guard_problems(state: Dict[str, Any]) -> List[str]:
    """Why *state* is NOT a guarded node ([] = guarded).

    The one definition of "guarded", shared by the installer and the doctor.
    Scan-based on purpose: a node guarded BY HAND scans clean — the predicate
    never demands our own files exist.
    """
    probs: List[str] = []
    if not state.get("chronyd_path"):
        probs.append("chrony is not installed")
    if state.get("chrony_enabled") != "enabled":
        probs.append(f"{CHRONY_UNIT} is-enabled={state.get('chrony_enabled') or '?'}")
    if state.get("chrony_active") != "active":
        probs.append(f"{CHRONY_UNIT} is-active={state.get('chrony_active') or '?'}")
    ts = state.get("timesyncd_enabled", "")
    if ts not in TIMESYNCD_OK_STATES:
        probs.append(f"{TIMESYNCD_UNIT} is-enabled={ts or '?'} (want masked)")
    if state.get("timesyncd_active") == "active":
        probs.append(f"{TIMESYNCD_UNIT} is still ACTIVE")
    n = state.get("rtcsync_active")
    if n is None:
        probs.append("rtcsync state unreadable")
    elif n > 0:
        probs.append(f"{n} ACTIVE rtcsync directive(s) remain in the chrony conf")
    return probs


def planned_actions(state: Dict[str, Any]) -> List[str]:
    """The write steps the install script WOULD run for *state* (exact mirror
    of its branches, incl. the early scan-exit: a guarded node has NO plan)."""
    ts = state.get("timesyncd_enabled", "")
    if (state.get("chronyd_path")
            and ts in ("masked", "not-found")
            and not (state.get("rtcsync_active") or 0)
            and state.get("chrony_enabled") == "enabled"
            and state.get("chrony_active") == "active"):
        return []  # the script's early scan: unchanged, zero writes
    acts: List[str] = []
    if not state.get("chronyd_path"):
        acts.append("apt-get install -y chrony")
    if ts not in ("masked", "not-found"):
        acts.append(f"systemctl disable --now {TIMESYNCD_UNIT} && systemctl mask {TIMESYNCD_UNIT}")
    n = state.get("rtcsync_active") or 0
    if n > 0:
        acts.append(f"comment out {n} active rtcsync directive(s) in {MAIN_CONF} / {CONF_D}/*.conf")
    writes_cfg = n > 0 or not state.get("dropin_match")
    if not state.get("dropin_match"):
        acts.append(f"write {DROPIN_PATH}")
    if state.get("chrony_enabled") != "enabled":
        acts.append(f"systemctl enable {CHRONY_UNIT}")
    if state.get("chrony_active") != "active":
        acts.append(f"systemctl start {CHRONY_UNIT}")
    elif writes_cfg:
        acts.append(f"systemctl restart {CHRONY_UNIT}")
    return acts


def _result(node: str, outcome: str, message: str,
            state: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {"node": node, "outcome": outcome, "guarded": outcome in GUARDED_OUTCOMES,
            "message": message, "state": state or {}}


def _not_needed(node: str, state: Dict[str, Any], *, would: bool = False) -> Dict[str, Any]:
    name = state.get("gpu_name") or "no GPU name reported (nvidia-smi absent?)"
    return _result(node, OK_NOT_NEEDED,
                   f"not needed — GPU '{name}' is not a GB10; "
                   f"nothing {'would be ' if would else ''}touched on this node", state)


def _gb10_gate(node: str, state: Dict[str, Any], *, would: bool = False) -> Optional[Dict[str, Any]]:
    """None = the node IS a GB10, carry on. Else the not-needed / unreadable result.

    Applies-only-on-GB10 is the layer's own claim, so it is enforced client-side
    too: a node whose GPU name does not say GB10 is never reported guarded and
    never a fleet failure.
    """
    if state.get("gb10") is True:
        return None
    if state.get("gb10") is False:
        return _not_needed(node, state, would=would)
    return _result(node, ERROR, f"{node}: UNVERIFIABLE — GPU name unreadable "
                                f"(no HSCC_GB10 answer) — cannot tell whether this node is a GB10")


def _run(node: str, mode: str, ssh_cmd: Runners, timeout: int) -> Dict[str, Any]:
    """One round trip → ``{"ok", "lines", "state", "error"}`` (never raises)."""
    try:
        res = ssh_cmd(command_for(mode), timeout)
    except Exception as e:  # a per-node fault must not abort a fleet pass
        return {"ok": False, "error": f"unexpected {type(e).__name__}: {e}"}
    if not isinstance(res, dict):
        return {"ok": False, "error": f"transport returned {type(res).__name__}"}
    lines = _hscc_lines(res.get("stdout") or "")
    rc = lines.get("HSCC_RC")
    if rc != "0":
        why = lines.get("HSCC_MSG") or (res.get("stderr") or "").strip() \
            or res.get("error") or f"probe incomplete (rc={rc!r})"
        return {"ok": False, "error": why, "lines": lines}
    return {"ok": True, "lines": lines, "state": _state_from(lines)}


def probe_node(node: str, *, ssh_cmd: Runners, timeout: int = 30) -> Dict[str, Any]:
    """Read-only per-node verdict (the doctor's surface). Never writes."""
    r = _run(node, "state", ssh_cmd, timeout)
    if not r["ok"]:
        return _result(node, ERROR, f"{node}: UNVERIFIABLE — {r['error']}")
    gated = _gb10_gate(node, r["state"])
    if gated:
        return gated
    probs = guard_problems(r["state"])
    if probs:
        return _result(node, ERROR, f"{node}: NOT GUARDED — {'; '.join(probs)}", r["state"])
    return _result(node, OK_UNCHANGED,
                   "clock guard holds (chrony enabled+active, "
                   f"{TIMESYNCD_UNIT} off, no active rtcsync)", r["state"])


def guard_node(node: str, *, ssh_cmd: Runners, dry_run: bool = False,
               timeout: int = 60) -> Dict[str, Any]:
    """Ensure *node* is guarded; read-back verified. Never raises."""
    if dry_run:
        r = _run(node, "state", ssh_cmd, timeout)
        if not r["ok"]:
            return _result(node, ERROR, f"{node}: UNVERIFIABLE — {r['error']}")
        gated = _gb10_gate(node, r["state"], would=True)
        if gated:
            return gated
        acts = planned_actions(r["state"])
        return _result(node, OK_APPLIED if acts else OK_UNCHANGED,
                       ("would: " + "; ".join(acts)) if acts
                       else "already guarded — would be a no-op", r["state"])
    r = _run(node, "install", ssh_cmd, timeout)
    if not r["ok"]:
        return _result(node, ERROR, f"{node}: {r['error']}")
    action = r["lines"].get("HSCC_ACTION") or "applied"
    if action == "not-needed":
        return _not_needed(node, r["state"])
    if r["state"].get("gb10") is not True:
        # the script claims it ran steps on a node that cannot confirm GB10 —
        # that must never read as a guarded (or even a plain applied) fleet.
        return _result(node, ERROR,
                       f"{node}: install reported {action} but the GPU name does "
                       f"not confirm GB10 — refusing to report the guard as taken")
    done = r["lines"].get("HSCC_ACTIONS", "").split()
    probs = guard_problems(r["state"])
    if probs:
        return _result(node, ERROR,
                       f"{node}: install reported {action} but read-back says: "
                       f"{'; '.join(probs)}", r["state"])
    return _result(node, OK_UNCHANGED if action == "unchanged" else OK_APPLIED,
                   f"guarded ({'no writes' if action == 'unchanged' else ', '.join(done)})"
                   if action != "unchanged" else
                   "already guarded — no-op (no writes, no systemctl calls)",
                   r["state"])


def unguard_node(node: str, *, ssh_cmd: Runners, timeout: int = 60) -> Dict[str, Any]:
    """Explicit rollback: remove our drop-in, restore timesyncd, stop chrony."""
    r = _run(node, "uninstall", ssh_cmd, timeout)
    if not r["ok"]:
        return _result(node, ERROR, f"{node}: {r['error']}")
    if r["lines"].get("HSCC_ACTION") == "not-needed":
        return _not_needed(node, r["state"])
    return _result(node, OK_APPLIED,
                   f"rolled back ({r['lines'].get('HSCC_ACTION', 'rolled-back')}): "
                   "timesyncd restored, chrony disabled, drop-in removed — rtcsync "
                   "comment lines stay commented by design", r["state"])


def guard_fleet(nodes: List[str], *, ssh_factory: Callable[[str], Runners],
                dry_run: bool = False, uninstall: bool = False,
                config_path: Optional[str] = None,
                timeout: int = 60) -> Dict[str, Any]:
    """Apply the policy across *nodes*. ``ok`` only when every node is
    guarded (or the layer is opted out) — "3 of 4 guarded" is not a success."""
    cfg = guard_config(config_path)
    results: List[Dict[str, Any]] = []
    for node in nodes:
        if uninstall:
            results.append(unguard_node(node, ssh_cmd=ssh_factory(node), timeout=timeout))
        elif not cfg["enabled"]:
            results.append(_result(node, SKIP_DISABLED,
                                   f"{NODE_RECOVERY_KEY}.{GUARD_SUBKEY}=false — skipped; an "
                                   f"earlier guard stays until `install_node_clock_guard.py "
                                   f"--uninstall --apply --hosts {node}`"))
        else:
            results.append(guard_node(node, ssh_cmd=ssh_factory(node),
                                      dry_run=dry_run, timeout=timeout))
    if uninstall:
        bad = [r for r in results if r["outcome"] == ERROR]
    else:
        bad = [r for r in results if r["outcome"] not in SATISFIED_OUTCOMES
               and r["outcome"] != SKIP_DISABLED]
    return {"ok": not bad, "dry_run": dry_run, "uninstall": uninstall,
            "enabled": cfg["enabled"], "config_error": cfg["config_error"],
            "nodes": results,
            "guarded": [r["node"] for r in results if r["guarded"]],
            "not_needed": [r["node"] for r in results if r["outcome"] == OK_NOT_NEEDED],
            "needing_attention": [{"node": r["node"], "message": r["message"]} for r in bad]}


def bootstrap_lines(summary: Dict[str, Any]) -> List[str]:
    """``OK|`` / ``WARN|`` lines for bootstrap.sh (first line = stage verdict)."""
    n = len(summary["nodes"])
    if not summary["enabled"]:
        return [f"OK|node clock guard skipped — {NODE_RECOVERY_KEY}.{GUARD_SUBKEY} is false"]
    if not n:
        return ["WARN|no nodes were checked — is the sparkrun cluster configured?"]
    verb = "planned (dry-run, nothing written)" if summary["dry_run"] \
        else "guarded or not-needed, read-back verified"
    # a not-needed node is a SATISFIED node: the layer deliberately skips it.
    fine = len(summary["guarded"]) + len(summary.get("not_needed", []))
    out = [f"{'OK' if summary['ok'] else 'WARN'}|node clock guard {verb} on "
           f"{n if summary['dry_run'] else fine}/{n} node(s)"]
    for r in summary["nodes"]:
        out.append(f"{'OK' if r['outcome'] != ERROR else 'WARN'}|{r['node']}: {r['message']}")
    if summary["config_error"]:
        out.append(f"WARN|config: {summary['config_error']}")
    return out


# ── doctor check ────────────────────────────────────────────────────────────

CHECK_NAME = "node clock guard (node-recovery)"


def _resolve_node_hosts() -> List[str]:
    """Resolve the cluster hosts through doctor.py's ONE ``_node_hosts()``.

    An empty-hosts caller does not know the topology — doctor.py does, and it
    resolves the same way for its own row. Reuse that reader; no second
    transport. Lazy import: doctor.py imports this module, so a module-level
    import would be circular. Tests drive it offline through the proven seam
    ``doctor._run_cluster_list``.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import doctor  # noqa: PLC0415 - lazy: doctor.py imports this module
    return doctor._node_hosts()


def doctor_check(hosts: List[str], *, ssh_factory: Optional[Callable[[str], Runners]] = None,
                 config_path: Optional[str] = None,
                 timeout: int = 30) -> Dict[str, Any]:
    """Check-shaped dict (name/ok/detail/fix/fatal). Non-fatal; read-only.

    ``hosts`` empty is not an answer — resolve via ``_resolve_node_hosts()``
    first; only a genuinely unresolvable cluster reports the named error.
    """
    cfg = guard_config(config_path)
    if not cfg["enabled"]:
        return {"name": CHECK_NAME, "ok": True, "fatal": False, "fix": "",
                "detail": f"opted out ({NODE_RECOVERY_KEY}.{GUARD_SUBKEY}=false)"}
    if not hosts:
        hosts = _resolve_node_hosts()
    if not hosts:
        return {"name": CHECK_NAME, "ok": False, "fatal": False,
                "detail": "no cluster hosts resolved — the guard cannot be verified",
                "fix": "Resolve the cluster topology (sparkrun cluster list)."}
    factory = ssh_factory or _default_ssh_factory()
    rows = [probe_node(h, ssh_cmd=factory(h), timeout=timeout) for h in hosts]
    bad = [r for r in rows if not r["guarded"] and r["outcome"] != OK_NOT_NEEDED]
    satisfied = [r for r in rows if r["guarded"] or r["outcome"] == OK_NOT_NEEDED]
    n_g = sum(1 for r in satisfied if r["guarded"])
    detail = (f"{len(satisfied)}/{len(rows)} node(s) satisfied "
              f"({n_g} guarded, {len(satisfied) - n_g} not needed)"
              + ("; " + "; ".join(r["message"] for r in bad) if bad else ""))
    if cfg["config_error"]:
        detail += f"; config: {cfg['config_error']}"
    return {"name": CHECK_NAME, "ok": not bad, "fatal": False, "detail": detail,
            "fix": ("" if not bad else
                    "Re-run bootstrap, or: python3 hscc-bootstrap/install_node_clock_guard.py "
                    "--apply --hosts <node,...> (needs NOPASSWD sudo on the node)")}


# ── production transport + CLI ──────────────────────────────────────────────

def _refused(_cmd: str, _timeout: int) -> Dict[str, Any]:
    return {"ok": False, "stdout": "", "stderr": "production ssh transport refused "
            "inside a pytest process — inject ssh_factory", "code": None}


def _default_ssh_factory() -> Callable[[str], Runners]:
    """The installers' sanctioned sparkrun route, bound per node; refused under pytest."""
    if doctor_rows.under_pytest():
        return lambda _host: _refused
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    import install_notifier_mask as nm  # noqa: PLC0415 - shares its bridge resolution
    return lambda host: (lambda cmd, to: nm._default_ssh(host, cmd, to))


def parse_hosts(argv: List[str]) -> List[str]:
    """``--hosts a,b c`` → [a, b, c] (bootstrap passes one comma-joined arg)."""
    if "--hosts" not in argv:
        return []
    i = argv.index("--hosts")
    hosts: List[str] = []
    for tok in argv[i + 1:]:
        if tok.startswith("--"):
            break
        hosts.extend(h for h in tok.split(",") if h)
    return hosts


def _parser() -> argparse.ArgumentParser:
    """Strict CLI: a typo must never turn into a live clock-config write on the fleet."""
    ap = argparse.ArgumentParser(
        allow_abbrev=False,
        description="Guard the node clock source on GB10 cluster nodes (chrony owns "
                    "time, timesyncd masked, rtcsync commented). Applies ONLY on "
                    "nodes whose GPU name contains GB10 — other nodes report "
                    "'not needed' and are left untouched. The default is a "
                    "dry-run plan; pass --apply to write.")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true",
                      help="install (or with --uninstall, roll back) the guard")
    mode.add_argument("--dry-run", action="store_true",
                      help="explicitly select the default dry-run plan")
    ap.add_argument("--uninstall", action="store_true",
                    help="documented rollback instead of installing: drop-in removed, "
                         "timesyncd restored, chrony disabled (needs --apply)")
    ap.add_argument("--hosts", nargs="+", metavar="HOST", default=None,
                    help="node addresses, comma- or space-separated (default: "
                         "sparkrun cluster list)")
    ap.add_argument("--config", default=None,
                    help="cluster.json to read the opt-out from")
    ap.add_argument("--bootstrap-lines", action="store_true",
                    help="OK|/WARN| report lines")
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = _parser()
    if not argv:
        parser.print_help()
        return 2
    ns = parser.parse_args(argv)
    hosts: List[str] = []
    for tok in ns.hosts or []:
        hosts.extend(h for h in tok.split(",") if h)
    if not hosts:
        here = os.path.dirname(os.path.abspath(__file__))
        if here not in sys.path:
            sys.path.insert(0, here)
        import install_notifier_mask as nm  # noqa: PLC0415
        hosts = nm._hosts_from_detect()
    if not hosts:
        print(json.dumps({"ok": False, "error": "no hosts: pass --hosts or configure a "
                                                "sparkrun cluster"}))
        return 2
    summary = guard_fleet(hosts, ssh_factory=_default_ssh_factory(),
                          dry_run=not ns.apply, uninstall=ns.uninstall,
                          config_path=ns.config)
    if ns.bootstrap_lines:
        print("\n".join(bootstrap_lines(summary)))
    else:
        print(json.dumps(summary, indent=2))
    return 0 if summary["ok"] else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
