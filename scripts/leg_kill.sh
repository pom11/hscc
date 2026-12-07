#!/usr/bin/env bash
# A kill that cannot land on a stranger (t_0e2c7728).
#
# Sourced by scripts/run_tests.sh where the fatal-signal traps are armed —
# before any trap can fire, because these functions are what a dying shell
# still has to be able to call. Callable-free: the contract is the SOURCED
# one, and the tests source this file, set the pack's globals by hand, and
# call `_kill_live_legs` directly, because the bug is a PID-reuse race that
# only a SYNTHETIC window can reproduce deterministically (you cannot make
# macOS hand a chosen pid to a chosen process on demand).
#
# THE BUG this closes: a leg exits, macOS reuses its pid, a later
# cleanup/EXIT trap sweeps the window `P_HEAD..P_NEXT` and SIGKILLs the
# stale pid — now a stranger. Observed victims were the merge-queue gates
# hosting the very run that killed them (scripts leg dead at ~90 s under
# the gate while the same sha passed the same leg in CI at 3m14s).
#
# THE CONTRACT of every kill issued here: it only ever reaches a pid whose
# live `ps -o lstart=` still equals the start-time recorded at launch, and
# only for entries the pack has not reaped. A PID alone is never
# authorization. No name-based sweep is added or welcome here — the RULE
# comment in run_tests.sh (never pattern-kill a generic script name) stays
# true; verification by identity is strictly narrower than a name match,
# not broader.
#
# Globals read (set by the pack in run_tests.sh, set by the test harness
# to whatever the case needs):
#
#   PARALLEL_MODE  0/1 — serial runs have no window, and no kill.
#   P_HEAD P_NEXT   the window `[P_HEAD, P_NEXT)` of launch slots.
#   P_PID[k]       the pid recorded when slot k was launched.
#   P_START[k]     that pid's `ps -o lstart=` (whitespace-squeezed),
#                  recorded at launch. Empty = unverifiable = never kill.
#   P_DONE[k]      1 once the slot has been reaped (`wait`ed). Its pid is
#                  then FREE — the OS may hand it to anyone. And a reaped
#                  leg is already wholly gone: the wrapper exits only
#                  after its pytest returned, so there is nothing of ours
#                  left behind that slot to chase.
_leg_pid_ours() {
  # $1 = pid recorded at launch, $2 = start-time recorded at launch.
  # True iff a still-listed process answers to that pid with EXACTLY that
  # start-time — the same process we launched, not a reuse of its number.
  #
  # Why lstart and not etime: etime counts up, so two reads of the SAME
  # process differ, and the comparison has to be exact to be safe.
  # Why not procfs: the fleet's gates are macOS, where /proc does not
  # exist. `ps -o lstart=` is the macOS-safe identity the card names.
  #
  # A finished-but-unreaped child (a zombie) still answers ps with its
  # lstart, so this stays TRUE for a leg that died mid-pack — exactly the
  # entry whose group may still hold live grandchildren, which the group
  # kill below exists to reach. A reaped-then-reused pid answers with the
  # STRANGER's start-time (or nothing at all) and fails the comparison.
  #
  # Empty record = we could not vouch for it at launch = never kill.
  # Fail-closed is the whole point: a leaked leg costs CPU on this host;
  # a SIGKILL to a stranger costs someone else's card.
  [ -n "${1:-}" ] && [ -n "${2:-}" ] || return 1
  local _now
  _now="$(ps -o lstart= -p "$1" 2>/dev/null | tr -s ' ')"
  [ -n "$_now" ] && [ "$_now" = "$2" ]
}

_kill_live_legs() {
  # With a bounded pack (t_6c2123f9) a kill that only stops the shell leaves the
  # legs in flight: they would keep burning CPU on a host running the fleet
  # control plane and keep the log's write end open. Kill the ones we started,
  # by pid, in the range the cursors describe — never by name (the RULE in
  # run_tests.sh). `set -m` in the pack gives every leg its own process group,
  # so the group kill reaches the pytest AND the children IT spawned (a leg
  # that shells out to bootstrap.sh leaves a grandchild behind otherwise).
  #
  # Every kill is gated on `_leg_pid_ours` (t_0e2c7728): the window is exactly
  # the set of slots a stale pid can sit in, so "iterate the window and kill"
  # is the bug, not the wiring around it.
  if [ "${PARALLEL_MODE:-0}" -eq 1 ] 2>/dev/null; then
    local _k _pid
    _k="${P_HEAD:-0}"
    while [ "$_k" -lt "${P_NEXT:-0}" ]; do
      _pid="${P_PID[$_k]:-}"
      # Reaped (pid freed, nothing of ours left), unrecorded, or answered as
      # a different process — all three read the same way: no kill.
      if [ -n "$_pid" ] && [ -z "${P_DONE[$_k]:-}" ] \
         && _leg_pid_ours "$_pid" "${P_START[$_k]:-}"; then
        kill -- "-$_pid" 2>/dev/null
        kill "$_pid" 2>/dev/null
      fi
      _k=$((_k+1))
    done
  fi
}
