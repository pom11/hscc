#!/usr/bin/env bash
# gate_lifecycle.sh — the queue gate saying out loud, to a FILE, who it is.
#
# WHY (t_2ae3ae18). A queue gate is a plain scripts/run_tests.sh running
# under the queue dir. To every other session on the host it exists only as
# a `ps` row — nothing said it was a gate, and nothing said its pids were
# spoken for. On 2026-12-24 a worker's hygiene attempt — a wildcard-shaped
# kill sweep, the same class this repo has banned in prose twice — matched
# rows belonging to a live queue gate and SIGTERMed it mid-run: rc=143, a
# PR's gate reported a false red, and the "who did this" investigation cost
# a card. Prose bans have not held twice; this is the mechanical half:
# the gate PUBLISHES itself, so a kill candidate can be checked against a
# file BEFORE a signal is sent.
#
# THE CONTRACT, and what every reader may rely on:
#   * a single JSON file, republished (atomic tmp+mv) at runner-start, at
#     every leg start and every leg end, and at runner-end;
#   * it names the runner (pid + `ps -o lstart=`, the same identity pair
#     scripts/pid_identity.py requires before any kill of OURS fires) and
#     every live leg (its wrapper pid, plus the resolved child pytest one
#     level down — the discovery leg_heartbeat.sh already uses);
#   * an empty `pytest_pid` means "not resolvable at this moment" — e.g.
#     the serial posture, where the leg RUNS AS the runner's own pid and
#     resolving a sibling child would mislabel it;
#   * every failure path is silent. Publication is a gate-side opt-in
#     (env GATE_LIFECYCLE_FILE, set by the queue when IT starts a gate);
#     a write that cannot land must never red a leg or slow the run.
#
# HOW A READER USES IT: before signalling a pid you did not record from
# your own spawn, look for it in every file under
# <queue root>/.gate-lifecycle/ — a pid listed there, or a CHILD of a
# listed pid (pgrep -P), is not yours. Staleness is checked the honest way:
# re-ask `ps -o lstart= -p <pid>` and compare to the recorded
# runner_lstart; a mismatch means the gate is gone and a stranger holds
# that number (pid reuse), so the entry constrains nobody.
#
# Callable-free, per scripts/leg_kill.sh: the tests source this file, set
# GATE_LIFECYCLE_FILE by hand, and call the writer directly. bash 3.2 only —
# no associative arrays, no `wait -n`, everything set -u safe.

# _gate_lifecycle_write <event> [live-legs]
#   event      — "runner-start" | "leg-start" | "leg-end" | "runner-end"
#   live-legs  — comma-separated "<leg>=<wrapper_pid>" entries for the legs
#                LIVE at this moment (the pack's own P_PID/P_DONE answer;
#                the serial path passes "<leg>=$$", i.e. the runner itself).
#   Reads: GATE_LIFECYCLE_FILE — unset/empty means nobody asked: silent no-op.
_gate_lifecycle_write() {
  [ -n "${GATE_LIFECYCLE_FILE:-}" ] || return 0
  local _event="${1:-update}"
  local _live="${2:-}"
  local _dir _tmp _body
  _dir="$(dirname "$GATE_LIFECYCLE_FILE")"
  mkdir -p "$_dir" 2>/dev/null || return 0
  _body="$(_gate_lifecycle_json "$_event" "$_live")" || return 0
  _tmp="$GATE_LIFECYCLE_FILE.$$.tmp"
  printf '%s\n' "$_body" > "$_tmp" 2>/dev/null || {
    rm -f "$_tmp" 2>/dev/null
    return 0
  }
  # rename(2) within one directory: a reader either sees the previous full
  # snapshot or the new one, never a half-written file.
  mv -f "$_tmp" "$GATE_LIFECYCLE_FILE" 2>/dev/null || rm -f "$_tmp" 2>/dev/null
  return 0
}

_gate_lifecycle_json() {
  # Emits the one-line JSON on stdout. Malformed entries are DROPPED, not
  # emitted: a reader must be able to json.loads every byte this file ever
  # holds, and a non-numeric pid upstream is a bug to lose, not to ship.
  local _event="$1" _rest="$2"
  local _first=1 _entry _leg _w _py

  printf '{"event":"%s","ts":%s,"runner_pid":%s,"runner_lstart":"%s","ppid":%s,"legs":[' \
    "$_event" "$(date +%s)" "$$" \
    "$(ps -o lstart= -p $$ 2>/dev/null | tr -s ' ')" "$PPID"
  while [ -n "$_rest" ]; do
    _entry="${_rest%%,*}"
    if [ "$_entry" = "$_rest" ]; then _rest=""; else _rest="${_rest#*,}"; fi
    _leg="${_entry%%=*}"
    _w="${_entry#*=}"
    case "$_w" in ''|*[!0-9]*) continue ;; esac
    _leg="${_leg//\"/}"
    _leg="${_leg//\\/}"
    _py=""
    if [ "$_w" != "$$" ]; then
      # A real wrapper: its one child IS the leg's pytest (`env` execs into
      # it). Empty answer = not exec'd yet, or already gone — publish "",
      # never a guess.
      _py="$(pgrep -P "$_w" 2>/dev/null | head -1)"
      case "$_py" in ''|*[!0-9]*) _py="" ;; esac
    fi
    # wrapper == runner: the serial posture. The leg runs INSIDE the
    # runner's pid/group; a `pgrep -P <runner>` answer would be some other
    # child (the heartbeat today) mislabelled as this leg's pytest. The
    # suppression IS the honest answer.
    [ "$_first" -eq 1 ] || printf ','
    _first=0
    if [ -n "$_py" ]; then
      printf '{"leg":"%s","wrapper_pid":%s,"pytest_pid":%s}' "$_leg" "$_w" "$_py"
    else
      printf '{"leg":"%s","wrapper_pid":%s,"pytest_pid":""}' "$_leg" "$_w"
    fi
  done
  printf ']}'
}
