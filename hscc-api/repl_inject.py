"""repl_inject — type into the operator's RUNNING Hermes REPL, as they would.

Ported from the operator's proven tool ~/bin/hermes-inject (findings doc
"tmux-as-source-of-truth", 2026-10-12). The iOS/API write path used to type
into a SECOND REPL that ``hermes serve`` hosts on the same session (serve
/api/pty), so the terminal REPL — and any /goal loop inside it — never saw
the message. This module types into the very pane on the operator's screen:
same process, same history, seen by a running goal, no second driver and no
turn-lease fight.

Mechanism (identical to the proven tool):
  * discovery: ``tmux list-panes -a`` -> for each pane tty, ``ps -t`` ->
    keep panes whose command is a ``hermes ... chat`` process (gateway/serve
    processes excluded), extract the profile from ``-p/--profile``. A pane's
    first chat-looking line may be a WRAPPER (a launcher such as the one that
    starts ``kronos-orch``, or ``hscc project chat <p>``) with the real
    ``hermes -p X chat`` child underneath it, so every line of the pane is
    scanned and the one that NAMES a profile wins (see
    :func:`pane_chat_command`).
  * resolution: EXACTLY ONE pane for the profile, or refuse. Never guess —
    a wrong injection target is worse than no injection (the operator's rule:
    never inject a REPL you did not pick).
  * modes: ``plain`` (no verb prefix), ``queue`` (``/queue add ``), ``steer``
    (``/steer ``) and ``auto`` = ``queue`` while busy else ``plain``. A
    running prompt means a plain message sent during a running turn
    INTERRUPTS it; ``auto`` therefore queues so a running goal is
    never cut off mid-work. Legacy ``interrupt`` == ``plain``. WHICH prompt
    means busy is a table, not a string — :data:`BUSY_MARKS` (the legacy
    ``msg=interrupt`` AND 1.0.2's ``cli.modern`` busy placeholder/footer
    renders AND the command-running hint; t_402507aa measured the old
    single-marker read calling a live mid-turn pane IDLE).
  * planning: :func:`plan` / :func:`plan_pane` answer "which pane, busy or
    idle, which verb" and touch nothing — the dry-run path (and the
    ``hscc orch inject --dry-run`` verb built on it) renders that, never a
    ``send-keys``.
  * delivery: tmux bracketed paste (load-buffer + ``paste-buffer -p -d``) so
    a multi-line message arrives as ONE message, then Enter.
  * block-awareness: a pane showing a Hermes dialog — approval
    ("Dangerous Command" / "Allow once"), question (clarify / slash-confirm)
    or any blocked-* state — REFUSES delivery: InjectError kind
    ``blocked`` (the 12-04 trap: an injected Enter answered an approval
    dialog). OSC 7501 is push-only and tmux consumes it, so the mirror
    seam :func:`read_program_state` returns None everywhere today and the
    SCREEN-SCRAPE gate (:func:`read_screen_state` — one read-only
    ``capture-pane`` of the pane BOTTOM, dialog markers only, and only
    INSIDE a structurally complete panel — prose quoting the words never
    gates). Capture error or no marker in the dialog region = no state =
    the pre-1.0.2 path, unchanged.

THE ONE PANE MATCHER LIVES HERE. :func:`pane_chat_command` /
:func:`pane_chat_profile` are public for the WHOLE repo, not just this
module: any consumer that asks "is this command line a Hermes REPL chat, and
under which profile?" calls them (today:
hscc-project/flightdeck/core/tmux_chat.py — the project-chat launch door,
doctor's REPL-visibility panel and the bootstrap REPL report). A consumer that
copies the predicate drifts from it, and GAP-C-3 is the measured proof: the
copy had grown a per-line ``default`` rule that contradicted the
prefer-profiled-sibling rule below. When a copy and this rule disagree, THIS
is the one that wins — so call it instead of re-deriving it.

All tmux/ps calls go through module-level seams (``run_tmux`` / ``run_ps``)
so unit tests never touch a real tmux server or the operator's panes.

THE SOCKET IS RESOLVED, NOT ASSUMED (t_4c5855a6). tmux finds its server socket
from ``TMUX``/``TMUX_TMPDIR`` and otherwise looks in ``/tmp`` only, and those
variables are exported by the INTERACTIVE shell rc — so a fresh shell (cron,
launchd, a non-interactive ssh command) that runs ``hscc orch inject`` aims
tmux at the wrong socket and every pane vanishes as ``found: none`` while the
operator's panes sit on the running server's socket. :func:`tmux_socket_args`
supplies the ``-S <socket>`` argument in exactly that case: it names the socket
of the tmux server that is actually running here, verified read-only before it
is used. See that function for the precedence and the refusal rules.
"""

from __future__ import annotations

import ast
import os
import re
import stat
import subprocess
import sys
import time
import uuid

BUSY_MARK = "msg=interrupt"          # shown in the prompt line while a turn runs
REPLY_BOX = "☤ Hermes"               # header of the assistant's reply box

#: EVERY prompt string that means "a turn or a slash command is RUNNING", the
#: one busy vocabulary :func:`busy_from_screen` reads. ``BUSY_MARK`` is only
#: the OLD (``cli.tui.placeholder_busy``) render and 1.0.2's default
#: ``cli.modern`` layout does not print it at all — measured on this repo's
#: own real-pane capture ``tests/fixtures/repl_inject_panels/busy_midturn.txt``
#: (a live REPL, mid-turn, 2026-12-12): the string ``msg=interrupt`` appears
#: NOWHERE in it, so the marker-only read called that pane IDLE and a
#: ``--dry-run`` printed ``(idle) -> plain`` for a pane whose next plain
#: message would have interrupted (t_402507aa — the reviewer's
#: "``inject --dry-run`` goes IDLE during compaction"). Each entry below is a
#: Hermes locale string (``locales/en.yaml``), not an invention, and each is
#: ABSENT from the idle capture ``idle_clean.txt``:
#:   modern busy placeholder (``cli.modern.placeholder_busy_{steer,
#:   interrupt,queue}``), e.g. 'type to redirect this turn · Tab queues it
#:   for after' — the row directly above the input line while a turn runs;
#:   modern footer hint cluster (``cli.modern.hint_*``),
#:   'enter interrupt · tab queue · ctrl+c stop' — busy-only: the idle
#:   footer carries the model/ctx row and no hint cluster;
#:   command-running hint (``cli.stream.hint_command_running``),
#:   '⠋ command in progress · …' — what a SLASH COMMAND renders while it
#:   runs, and the render a manual ``/compress`` leaves on the pane
#:   (``cli_session_mixin`` wraps the compaction in
#:   ``_busy_command(t('cli.session.compress_busy'))``), which is the exact
#:   state the card reported.
#: Locale caveat, stated rather than hidden: these are the EN strings, same
#: as :data:`SCREEN_MARKERS` and the pre-existing ``BUSY_MARK``, so a
#: non-English ``locales/*.yaml`` is already outside this vocabulary and
#: stays there (it reads idle, as it does today).
BUSY_MARKS = (
    BUSY_MARK,                        # legacy cli.tui.placeholder_busy
    "type to steer",                  # modern placeholder_busy_steer
    "type to redirect",               # modern placeholder_busy_interrupt
    "type to queue",                  # modern placeholder_busy_queue
    "enter interrupt",                # modern footer: hint_interrupt
    "tab queue",                      # modern footer: hint_queue
    "command in progress",            # cli.stream.hint_command_running
)

# Modes (operator naming contract, same as ~/bin/hermes-inject):
#   plain   -> no verb prefix (the reference tool's `interrupt`; a plain
#              message sent while a turn runs is what INTERRUPTS it)
#   queue   -> "/queue add " (never cuts off a running turn; the explicit
#              `add` form cannot be mistaken for queue management)
#   steer   -> "/steer "
#   auto    -> queue when the pane is busy, plain when it is idle
# `interrupt` is kept as a legacy alias of `plain` so callers written against
# the old vocabulary keep working; the resolved mode in any receipt is always
# the canonical name, never `interrupt`.
MODES = ("auto", "plain", "queue", "steer")
LEGACY_MODES = ("interrupt",)            # accepted, normalised to `plain`

# The ONE verb table in the repo: resolved mode -> what gets typed first.
VERB_PREFIX = {"plain": "", "queue": "/queue add ", "steer": "/steer "}

# --------------------------------------------------------------------------- #
# PROGRAM STATE — the block-awareness gate (Hermes 1.0.2 OSC 7501)
#
# Hermes 1.0.2 reports its CLI program state over the Program Status Protocol
# (OSC 7501, ``display.program_status``, default ON):
# ``ESC ] 7501 ; state=<s> : app=hermes [: kind=<k> ] [: msg=<b64> ] ESC \\``
# with wire states idle/working/done/blocked/error and blocked kinds
# permission/question/auth (hermes_cli/terminal_notify.py,
# ``program_status_sequence``). A report fires ONLY on a change
# (cli_chat_turn_mixin ``_sync_program_status`` re-reports under
# ``if key != self._program_status_last``) — there is no re-query a pane.
#
# WHY A READER RETURNS NOTHING TODAY — measured 2026-12-12 (t_c0183b8c),
# against the operator's 11 live REPL panes (read-only) and a throwaway tmux
# 3.8 server with a clean throwaway probe (marker digits only inside the
# emitting script, never in a typed command):
#   * tmux consumes a raw OSC 7501 — Hermes writes it UNWRAPPED
#     (``_emit_osc_sequence``/``write_tty``; the DCS ``\\ePtmux;`` passthrough
#     wrapper exists but 1.0.2 applies it only to clipboard/inline-image
#     OSCs), and no capture-pane form (-p, -e, scrollback) leaves any trace of
#     it. tmux exposes no program-status format, hook or command.
#   * pipe-pane sees the raw bytes, but a tap set at inject time captures
#     only FUTURE output — and a state-change stream has no next event for a
#     pane that stopped changing. A tap is also a per-pane mutation.
#   * the session/gateway surface has no program state either:
#     ``hermes gateway service-status`` answers with gateway-service facts,
#     and a profile's state.db has no program/approval table (measured: table
#     list + ``session_turn_leases`` is turn-liveness only).
# So ``hscc orch inject`` may NOT pretend to have a state QUERY:
# :func:`read_program_state` is the ONE reader seam, it returns None on every
# host today, and None means "no state" -> the pre-1.0.2 path (screen-scrape
# busy detection) runs exactly as before. A program-state MIRROR producer
# (the smallest hermes-side addition: write each 7501 report to a per-pane
# record as it is emitted) is the prerequisite for a non-None reader; when it
# lands, only this function changes.
#
# The gate itself is real code the moment any reader can answer: an
# injected Enter answering an approval dialog is the 2026-12-04 incident, and
# every state value below has a pinned allow/refuse decision + a unit test.
# --------------------------------------------------------------------------- #

#: The canonical pane program-state names this module reasons about. The
#: blocked names are the 7501 ``(state=blocked, kind=…)`` pairs spelled out,
#: because the card's refusal vocabulary (blocked-on-approval /
#: blocked-on-question) must be readable in a receipt without a second
#: decode step; a bare ``blocked`` is the spec's no-kind report.
PROGRAM_STATES = ("idle", "working", "done", "error", "blocked",
                  "blocked-on-approval", "blocked-on-question",
                  "blocked-on-auth")

#: 7501 blocked kind -> the canonical name. ``permission`` is the approval
#: dialog — the exact 12-04 shape (injected Enter answered one).
_BLOCKED_KIND_NAMES = {"permission": "blocked-on-approval",
                       "question": "blocked-on-question",
                       "auth": "blocked-on-auth"}

#: The ONE decision rule: any blocked-* (or bare blocked) refuses injection.
#: An approval, question, slash-confirm, sudo/secret or connector dialog all
#: block the pane behind a keystroke-answering prompt, and an injected verb
#: prefix or Enter goes to THAT prompt, not to the chat input.
def program_state_blocks(state: str | None) -> bool:
    """True = REFUSE the injection; False = allow. None (no state) allows:
    with no state available the module keeps the pre-1.0.2 behaviour, which
    is the shipped, operator-known risk surface — a missing reader must
    never refuse a message, and a refusal is never invented from noise."""
    return bool(state) and state.startswith("blocked")


def parse_program_status(payload: str) -> str | None:
    """A 7501 report (full sequence, or just the ``:``-joined pairs) to one
    of :data:`PROGRAM_STATES`; anything unrecognized or absent is None.

    Fail-open to None BY DESIGN: this parser guards a refusal, so it must
    never raise, and a malformed or unknown report must not refuse a
    delivery — no state means exactly today's behaviour, nothing invented.
    A ``state=clear`` report (the pane's Hermes record was removed, e.g. it
    quit) reads as None: back at a shell, no program state applies.
    Idempotent: a canonical name in reads back as itself, so a future mirror
    storing canonical values round-trips through this same function.
    """
    if not payload:
        return None
    text = payload.strip()
    if text in PROGRAM_STATES:
        return text
    # Strip a leading OSC introducer (ESC ] 7501 ;) and either terminator.
    if "\x1b]" in text:
        text = text.split("7501;", 1)[-1]
        text = text.split("\x1b\\", 1)[0].split("\x07", 1)[0]
    state = kind = ""
    for pair in text.split(":"):
        key, sep, val = pair.partition("=")
        if not sep:
            continue
        if key == "state":
            state = val.strip()
        elif key == "kind":
            kind = val.strip()
    if state == "blocked":
        return _BLOCKED_KIND_NAMES.get(kind, "blocked")
    return state if state in PROGRAM_STATES else None


def read_program_state(pane_id: str, target: str) -> str | None:
    """THE 7501 pane program-state reader seam — returns None on every host today.

    Nothing may be queried as long as OSC 7501 stays a push-only terminal
    report that tmux consumes (see the section note for the 2026-12-12
    measurements — capture-pane leaves zero trace, the state/gateway surface
    has no such field, and a pipe-pane tap sees only future bytes). This
    seam is where a MIRROR reader lands WHEN a mirror producer exists (the
    smallest hermes-side addition: persist each report as it is emitted);
    until then it must not touch tmux, ps or a database at all, so the
    inject path costs exactly what it cost before block-awareness.

    None here means "no mirror", and the gate then falls through to the
    SCREEN-SCRAPE reader below, which is the reader that answers TODAY.
    """
    return None


# --------------------------------------------------------------------------- #
# SCREEN-SCRAPE — the dialog gate that answers TODAY (t_357a7cd6)
#
# While no 7501 mirror exists, the gate reads the pane itself: one
# ``capture-pane -p -J -t <pane> -S -40`` — a READ, the same tmux verb
# is_busy already uses, so the gate adds no new mutation to the inject path.
# The 1.0.2 dialogs are visible on the BOTTOM of the pane by construction:
# every modal renders as a bordered panel directly above the input line and
# its footer hint, so only the last SCRAPE_BOTTOM_LINES non-empty lines of
# the capture are scanned. Scrolling a dialog away retires it, and a marker
# sitting in older scrollback (a dialog dismissed an hour ago) never
# refuses today's inject — that stale-prose false-positive is exactly why
# a whole-screen grep would be the wrong implementation.
#
# Markers are the 1.0.2 locale catalog's dialog strings (locales/en.yaml,
# cli.tui.*), pinned by fixtures captured from REAL panes
# (tests/fixtures/repl_inject_panels/):
#   approval    — the Dangerous Command panel ("Dangerous Command",
#                 "Allow once"), reviewer-measured on live 1.0.2 panes
#                 2026-12-11. A throwaway reproduction was ATTEMPTED
#                 five times 2026-12-12 and every synthetic-scratch
#                 delete request was auto-approved by the smart-approval
#                 Guardian before a panel could render; this class is
#                 pinned by its RENDER CONTRACT in the test file until a
#                 real live-dialog pane can be captured.
#   question    — the clarify panel ("… needs your input") and the
#                 slash-confirm footer ("Type 1/2/3 …"), both REPRODUCED
#                 2026-12-12 on a throwaway tmux server and captured from
#                 those real panes.
# Fail-open stays the rule: a capture error or no marker in the bottom
# region reads as None — "no state" — and inject proceeds as today.
# --------------------------------------------------------------------------- #

#: History depth for the scrape capture (the reviewer-pinned shape).
SCRAPE_CAPTURE_LINES = 40

#: How many non-empty BOTTOM lines of a capture form the dialog region.
#: Measured 2026-12-12: a rendered approval panel + its footer + input
#: rule spans ~20 lines above the pane's last line on a 32-row pane; 24
#: rows covers a taller terminal without reaching ordinary scrollback.
SCRAPE_BOTTOM_LINES = 24

#: (marker, canonical state) — table order is the tiebreak order. Titles
#: AND choice/footer lines are listed per dialog so one clipped row cannot
#: ungate a pane. A marker only counts INSIDE a drawn panel
#: (:func:`_panel_spans`) — prose that merely QUOTES the words (a review
#: note, a pasted summary, a printed instruction) is the realistic
#: false-positive on an otherwise clean pane (t_3b50de19 review) and must
#: never gate an inject.
SCREEN_MARKERS = (
    ("Dangerous Command", "blocked-on-approval"),
    ("Allow once", "blocked-on-approval"),
    ("needs your input", "blocked-on-question"),
    ("Type 1/2/3", "blocked-on-question"),
)

#: Panel border characters, from the REAL-pane fixtures: every 1.0.2
#: dialog renders as a rounded box — top border ``╭…╮`` (the clarify
#: title '… needs your input' sits INSIDE this row), framed body rows
#: ``│…`` (approval/slash-confirm choice rows), bottom border ``╰…╯``.
_PANEL_TOP, _PANEL_BODY, _PANEL_BOTTOM = "╭", "│", "╰"


def _panel_spans(lines):
    """Index spans of STRUCTURALLY COMPLETE panels in ``lines``.

    A panel is a top border (``╭…╮``), zero or more framed body rows
    (``│…``), and a closing bottom border (``╰…╯``) — the geometry every
    real-pane fixture shows. A run that breaks anywhere (missing top,
    missing bottom, an unframed row inside) is NOT a panel: quoting a
    marker in prose, or on a single stray ``│`` row, cannot open one.
    """
    spans = []
    cur = None
    for i, line in enumerate(lines):
        s = line.strip()
        if cur is None:
            if len(s) > 1 and s[0] == _PANEL_TOP and s[-1] == "╮":
                cur = [i]
        elif len(s) > 1 and s[0] == _PANEL_BOTTOM and s[-1] == "╯":
            cur.append(i)
            spans.append(cur)
            cur = None
        elif s[:1] == _PANEL_BODY:
            cur.append(i)
        else:
            cur = None
    return spans


def screen_state_from_text(text: str) -> str | None:
    """The dialog a pane-bottom capture shows, or None.

    Pure (no tmux). Two independent anchors must BOTH hold for a
    refusal: (1) STRUCTURE — the marker sits inside a structurally
    complete panel (:func:`_panel_spans`), so prose quoting 'Allow once'
    never gates; (2) SCOPE — the marker row is among the last
    :data:`SCRAPE_BOTTOM_LINES` non-empty lines, so a panel long scrolled
    out of the dialog region never gates either. Unknown or absent
    markers read as None — a refusal is never invented.
    """
    lines = text.splitlines()
    nonempty = [i for i, l in enumerate(lines) if l.strip()]
    region = set(nonempty[-SCRAPE_BOTTOM_LINES:])
    for marker, state in SCREEN_MARKERS:
        for span in _panel_spans(lines):
            if any(i in region and marker in lines[i] for i in span):
                return state
    return None


def read_screen_state(pane: str, screen_fn=None) -> str | None:
    """The screen-scrape reader: the pane's bottom region, mapped to a state.

    ``capture-pane -p -J`` at -S -40 (a read; ``-J`` joins soft-wrapped
    rows so a wrapped marker still matches whole). A capture that FAILS is
    "no state" (None), never a refusal and never a raise: the gate may
    cost a delivery nothing it cannot survive, matching the fail-open rule
    the 7501 reader already follows.
    """
    def _default_capture(p: str) -> str:
        return run_tmux("capture-pane", "-p", "-J", "-t", p,
                        "-S", f"-{SCRAPE_CAPTURE_LINES}")

    try:
        text = (screen_fn or _default_capture)(pane)
    except Exception:
        return None
    return screen_state_from_text(text)


class InjectError(Exception):
    """Refusal or transport failure.

    ``kind``: no_panes | ambiguous | ambiguous_server | tmux | empty | blocked.
    ``ambiguous`` is several PANES for one profile; ``ambiguous_server`` is
    several live tmux SERVERS with no ``TMUX_TMPDIR`` naming one (t_4b3e3806)
    — two different operator fixes, so they never share a reason code."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.message = message


# --------------------------------------------------------------------------- #
# Subprocess seams (tests replace these; production shells out exactly like
# the reference tool).
# --------------------------------------------------------------------------- #

def _under_pytest() -> bool:
    """True inside a pytest run, **or in any process one spawned**.

    The ORIGINAL subprocess seams refuse to execute there: tests that forget to
    stub them must not list — let alone inject into — the operator's REAL panes
    (the operator's rule: no test may touch a live session). Stubbing
    repl_inject.run_tmux/run_ps replaces the module attribute, so the replaced
    function runs normally (identity check). Same guard style as doctor's
    run_doctor fleet-check skip.

    BOTH signals, on purpose. ``PYTEST_CURRENT_TEST`` is the channel that crosses
    a spawn (pytest exports it per item and every child inherits the environment);
    ``"pytest" in sys.modules`` is the one that covers this process OUTSIDE an item
    — the marker is unset while a module is being imported (measured on pytest
    9.1.1: unset at module import, set from session-fixture setup through item
    teardown), so a marker-only copy lets a live ``tmux``/``ps`` exec reached from
    collection, a plugin hook or an atexit path answer "no suite" and exec.

    This is a deliberate per-package copy, not drift: ``hscc_daemon`` keeps the same
    expression in ``hscc_daemon/suite_fence.py`` and the two dirs are deployed
    standalone into ``~/.hermes/plugins``, so neither can import the other (the
    ruling is in that module's docstring, t_fdbc24f9). The copies are pinned to
    agree — and against the expected answer, not only with each other — by
    ``hscc_daemon/tests/test_suite_fence_agrees_across_packages_t_251cd84f.py``.
    Stdlib-only and unable to fail, so a fence can never be the thing that raises.
    """
    return "pytest" in sys.modules or bool(
        os.environ.get("PYTEST_CURRENT_TEST"))


def _exec_tmux(argv, input_text: str | None = None, timeout: float | None = None,
               label: str | None = None) -> str:
    """The ONE place this module execs tmux: ``argv[0]`` is the binary.

    Guarded by the same hermeticity rule as :func:`run_tmux` (see the note on
    ``TMUX_BIN``): under pytest a real tmux may only be execed once a test has
    replaced the binary with a fake. A non-zero rc, a timeout or a missing
    binary is an InjectError of kind ``tmux`` — the caller decides whether that
    is fatal. Every failure also drops the cached socket resolution: a
    resolution a real tmux call just rejected must not be reused for the rest
    of a long-lived daemon's life.
    """
    if _under_pytest() and TMUX_BIN == _DEFAULT_TMUX_BIN and run_tmux is _ORIG_RUN_TMUX:
        raise InjectError(
            "tmux", "real tmux execution is disabled under pytest "
                    "(hermeticity guard) — stub repl_inject.run_tmux, or point "
                    "repl_inject.TMUX_BIN at a fake tmux")
    label = label or " ".join(list(argv)[1:3])
    try:
        p = subprocess.run(list(argv), input=input_text,
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        reset_tmux_socket_cache()
        raise InjectError("tmux",
                          f"tmux {label} timed out after {timeout}s")
    except FileNotFoundError:
        reset_tmux_socket_cache()
        raise InjectError("tmux",
                          f"tmux {label}: no {argv[0]!r} on PATH")
    if p.returncode != 0:
        reset_tmux_socket_cache()
        raise InjectError("tmux",
                          f"tmux {label} failed: {p.stderr.strip()}")
    return p.stdout


#: Budget for ONE tmux/ps call. The dry-run and delivery path had NO timeout
#: at all on these calls (only :data:`SOCKET_PROBE_TIMEOUT_S` bounded the
#: probe), so an unresponsive tmux server — the client blocks on the
#: server's lock, and a pane mid-redraw is exactly when an inject is
#: attempted — left ``hscc orch inject --dry-run`` sitting there printing
#: nothing: the "hangs" half of the reported defect, where the caller's only
#: signal is that the process never returns (t_402507aa). Bounded, the same
#: call refuses with a NAMED reason instead. Generous because a real capture
#: is sub-millisecond: 15s is ~4 orders of magnitude of slack, so this
#: fires only on a server that is genuinely not answering.
TMUX_CALL_TIMEOUT_S = 15.0


def run_tmux(*args: str, input_text: str | None = None) -> str:
    """Run tmux with argv; return stdout. Raise InjectError on non-zero rc.

    Hermeticity guard: under pytest the ORIGINAL seam raises instead of
    executing (a test must stub it explicitly) — no suite run can ever
    discover or type into a live operator pane.

    Every argv is prefixed with :func:`tmux_socket_args`, so ONE resolution
    decides the server for a whole call sequence: discovery and the
    ``send-keys`` that follows it can never land on two different servers.

    Bounded by :data:`TMUX_CALL_TIMEOUT_S` — a wedged server is a named
    ``tmux`` refusal, never a silent block.
    """
    return _exec_tmux([TMUX_BIN, *tmux_socket_args(), *args],
                      input_text=input_text, timeout=TMUX_CALL_TIMEOUT_S)


def run_ps(tty: str) -> str:
    """Commands running on ``tty`` (one per line), via ps.

    Same pytest guard as :func::func:`run_tmux`, and the same bound: a `ps`
    that never answers is a named ``tmux`` refusal (the module's one
    transport-failure kind), not a hung inject.
    """
    if _under_pytest() and run_ps is _ORIG_RUN_PS:
        raise InjectError(
            "tmux", "real ps execution is disabled under pytest "
                    "(hermeticity guard) — stub repl_inject.run_ps")
    try:
        return subprocess.run(["ps", "-t", tty.replace("/dev/", ""), "-o", "command="],
                              capture_output=True, text=True,
                              timeout=TMUX_CALL_TIMEOUT_S).stdout
    except subprocess.TimeoutExpired:
        raise InjectError("tmux",
                          f"ps -t {tty} timed out after {TMUX_CALL_TIMEOUT_S}s")


# Captured after definition: identity check for the hermeticity guards above.
_ORIG_RUN_TMUX = run_tmux
_ORIG_RUN_PS = run_ps


# --------------------------------------------------------------------------- #
# WHICH tmux SERVER: the socket resolution (t_4c5855a6)
#
# tmux finds its server by ONE rule (man tmux, -L): the socket named `default`
# in `<TMUX_TMPDIR or /tmp>/tmux-<uid>/`. TMUX_TMPDIR is exported by the
# INTERACTIVE shell rc, so a fresh shell — cron, launchd, an ssh one-liner, the
# waker — aims tmux at a directory the running server never used, and every
# pane vanishes as "found: none" while the operator's REPL sits on the running
# server's socket. The seam below supplies the `-S <socket>` argument tmux then
# cannot guess, and it is honoured by EVERY tmux call because every call goes
# through _exec_tmux/run_tmux.
# --------------------------------------------------------------------------- #

#: The tmux binary every call execs. A SEAM, not a setting: a test points it at
#: a fake tmux to exercise the real exec path, and the hermeticity guard reads
#: a replaced binary as "this test owns its tmux".
TMUX_BIN = "tmux"
_DEFAULT_TMUX_BIN = TMUX_BIN

#: tmux's own default socket dir and socket name (man tmux, -L).
TMUX_DEFAULT_TMPDIR = "/tmp"
TMUX_DEFAULT_SOCKET_NAME = "default"

#: Private-tmpdir conventions tmux servers are started with here that neither
#: TMUX_TMPDIR nor /tmp reveals. Measured on the reporting host (tmux 3.8): the
#: live server's socket was `~/.tmux/tmp/tmux-<uid>/default`, and
#: `tmux ls` from a shell with no TMUX_TMPDIR failed with
#: `error connecting to /private/tmp/tmux-<uid>/default (No such file or
#: directory)` — where `/tmp/tmux-<uid>/` held only a STALE socket file. So a
#: fix that scanned tmux's own default directory would have found nothing.
TMUX_PRIVATE_TMPDIRS = ("~/.tmux/tmp", "~/.tmux", "~/.local/tmp")

#: Budget for one read-only probe; a wedged server must not hang an inject.
SOCKET_PROBE_TIMEOUT_S = 5.0

_TMUX_SOCKET: str | None = None
_TMUX_SOCKET_RESOLVED = False


def reset_tmux_socket_cache() -> None:
    """Forget the resolved socket; the next tmux call discovers again.

    Also what a FAILED tmux call does: a resolution that tmux itself just
    rejected must not be reused for the rest of a long-lived daemon's life.
    """
    global _TMUX_SOCKET, _TMUX_SOCKET_RESOLVED
    _TMUX_SOCKET = None
    _TMUX_SOCKET_RESOLVED = False


def _is_our_socket(path: str) -> bool:
    """True for a unix socket this user owns — never another user's server."""
    try:
        st = os.stat(path)
    except OSError:
        return False
    return stat.S_ISSOCK(st.st_mode) and st.st_uid == os.getuid()


def discover_tmux_sockets(env=None) -> list[str]:
    """Every plausible tmux server socket on this host, in probe order.

    tmux's own default first, then the two per-user temp dirs a NON-interactive
    process actually gets (launchd, cron and sshd never source the rc that
    exports TMUX_TMPDIR), then the private-tmpdir conventions named above.
    Candidates only: nothing is believed until :func:`probe_socket` says a
    server answers on it — which is what makes stale socket files (a fixture
    left one in `/tmp/tmux-<uid>/` on the reporting host) harmless.
    """
    env = os.environ if env is None else env
    bases: list[str] = [TMUX_DEFAULT_TMPDIR]
    for key in ("TMPDIR", "XDG_RUNTIME_DIR"):
        v = (env.get(key) or "").strip()
        if v:
            bases.append(v)
    bases.extend(os.path.expanduser(d) for d in TMUX_PRIVATE_TMPDIRS)

    uid_dir = f"tmux-{os.getuid()}"
    out: list[str] = []
    seen: set[str] = set()
    for base in bases:
        root = os.path.join(base, uid_dir)
        try:
            names = sorted(os.listdir(root))
        except OSError:
            continue
        # tmux's own socket name first, then any -L server's socket.
        names.sort(key=lambda n: (n != TMUX_DEFAULT_SOCKET_NAME, n))
        for name in names:
            path = os.path.join(root, name)
            if not _is_our_socket(path):
                continue
            real = os.path.realpath(path)
            if real in seen:
                continue
            seen.add(real)
            out.append(path)
    return out


def probe_socket(socket: str) -> bool:
    """True when a tmux server ANSWERS on ``socket``.

    ``list-sessions`` is the least that can be asked of a server: it creates no
    session, reads no pane and types nothing — the only thing done to a socket
    that has not been proven to own panes. Any failure means "not a server hscc
    may use", including the pytest hermeticity guard (so an unstubbed test run
    discovers nothing and changes nothing).
    """
    try:
        _exec_tmux([TMUX_BIN, "-S", socket, "list-sessions"],
                   timeout=SOCKET_PROBE_TIMEOUT_S, label="list-sessions")
    except InjectError:
        return False
    return True


def tmux_server_socket(env=None) -> str | None:
    """The socket of the tmux server running here, or None for "tmux decides".

    None is the right answer twice over. When ``TMUX`` or ``TMUX_TMPDIR`` is
    set the operator has declared where the server is and tmux reads both
    itself (measured: ``TMUX`` even outranks ``TMUX_TMPDIR``) — hscc adds no
    argument at all, so the argv stays byte-identical to the pre-t_4c5855a6
    behaviour. And when nothing answers, tmux's own "no server running on
    <path>" is the message the operator should read, not a hscc invention.

    Two live servers with no declared socket is a REFUSAL, not a choice: this
    module's standing rule is that a wrong target is worse than no target, so
    the operator is asked to name one.
    """
    env = os.environ if env is None else env
    if (env.get("TMUX") or "").strip():
        return None
    if (env.get("TMUX_TMPDIR") or "").strip():
        return None
    live = [s for s in discover_tmux_sockets(env) if probe_socket(s)]
    if len(live) > 1:
        raise InjectError(
            "ambiguous_server",
            f"{len(live)} live tmux servers ({', '.join(live)}) and TMUX_TMPDIR "
            "is unset — name the one that holds your panes in TMUX_TMPDIR "
            "rather than let hscc guess")
    return live[0] if live else None


def tmux_socket_args(env=None) -> tuple[str, ...]:
    """The `-S <socket>` prefix for EVERY tmux call, or () for tmux's default.

    Resolved once per process (and again after any failed tmux call) so one
    discovery decides the whole call sequence — the pane listing and the
    ``send-keys`` that follows it can never straddle two servers.

    Under pytest with the REAL tmux binary this returns () without looking at
    the filesystem: a test owns its tmux (stub ``run_tmux``, or point
    ``TMUX_BIN`` at a fake), and a suite run never probes a live socket.
    """
    global _TMUX_SOCKET, _TMUX_SOCKET_RESOLVED
    if _under_pytest() and TMUX_BIN == _DEFAULT_TMUX_BIN:
        return ()
    if not _TMUX_SOCKET_RESOLVED:
        _TMUX_SOCKET = tmux_server_socket(env=env)
        _TMUX_SOCKET_RESOLVED = True
    return () if _TMUX_SOCKET is None else ("-S", _TMUX_SOCKET)



# --------------------------------------------------------------------------- #
# Pane discovery + busy detection (reference-identical parsing)
# --------------------------------------------------------------------------- #

#: The ONE profile-flag pattern in the repo — a chat command line's profile is
#: whatever ``-p/--profile`` names (space or ``=`` form). Exported so a consumer
#: that reads the flag off a *launch* argv (tmux_chat.target_profile) reuses
#: this instead of copying the regex: two copies of a pattern drift (GAP-C-3).
PROFILE_FLAG_RE = re.compile(r"(?:^|\s)(?:-p|--profile)[ =](\S+)")
_CHAT_MARK = " chat"
_GATEWAY_MARK = "gateway"            # never a REPL target (see pane_chat_command)
DEFAULT_PROFILE = "default"          # the reference tool's no-flag fallback
#: Hermes's managed launcher (``python3 -I -c "...; sys.argv = ['…/hermes',
#: '-p', 'general', 'chat']; ..."``) carries the real argv as a Python list
#: literal, which neither the flag pattern nor the chat marker can read.
_ARGV_LITERAL_RE = re.compile(r"sys\.argv = (\[[^\]]*\])")


def _argv_as_command_line(cmd: str) -> str:
    """``cmd`` with an embedded ``sys.argv = [...]`` literal appended as a plain
    space-joined command line, so the one flag/chat rule reads both launch forms.
    Anything that is not a clean list of strings leaves ``cmd`` unchanged."""
    m = _ARGV_LITERAL_RE.search(cmd)
    if not m:
        return cmd
    try:
        argv = ast.literal_eval(m.group(1))
    except (ValueError, SyntaxError):
        return cmd
    if not (isinstance(argv, list) and all(isinstance(a, str) for a in argv)):
        return cmd
    return f"{cmd} {' '.join(argv)}"


def normalize_mode(mode: str) -> str:
    """Canonical mode name, or InjectError.

    ``interrupt`` (the reference tool's old name for a no-verb send) is
    accepted as an alias of ``plain``; everything else must already be one of
    :data:`MODES`. ``auto`` stays ``auto`` here — it is resolved against the
    pane's busy state by :func:`resolve_mode`.
    """
    if mode == "interrupt":
        return "plain"
    if mode not in MODES:
        raise InjectError(
            "empty", f"unknown mode {mode!r} (want one of {MODES}"
                     f", or the legacy alias {LEGACY_MODES[0]!r})")
    return mode


def resolve_mode(mode: str, busy: bool) -> str:
    """The concrete mode to deliver with, given the pane's busy state.

    ``auto`` -> ``queue`` while busy (never cut off a running turn), ``plain``
    when idle. An explicit mode is honoured as asked — including ``plain``
    while busy, which is the one combination that interrupts, so callers that
    report to a human mark it (see :func:`plan_pane`).
    """
    mode = normalize_mode(mode)
    if mode == "auto":
        return "queue" if busy else "plain"
    return mode


def pane_chat_command(cmds) -> tuple[str, str] | None:
    """The ``(profile, command)`` of a pane's Hermes REPL, or None.

    THE canonical pane matcher — the ONE predicate in the repo that decides
    "is this command line a Hermes REPL chat, and under which profile".
    ``cmds`` are the ``ps -t <tty>`` command lines for that pane. A pane can
    hold BOTH a wrapper (a launcher script, or ``hscc project chat <p>``) AND
    the real ``hermes -p <profile> chat`` child, and the wrapper is frequently
    the FIRST line — the 2026-10-29 lesson from ~/bin/hermes-inject: taking
    the first chat-looking line labelled such a pane ``default`` (no ``-p`` on
    a launcher) and an inject by profile name then refused on the one pane
    that was actually right.

    Rule: scan every line; prefer the chat line that NAMES a profile; fall
    back to ``default`` only when NONE of them does. Gateway/serve command
    lines are never a REPL target.

    PUBLIC on purpose, and public to the whole repo: tmux_chat (the project
    chat launch door, doctor's REPL-visibility panel, the bootstrap REPL
    report) calls THIS function instead of re-deriving the rule. GAP-C-3 was
    exactly that re-derivation drifting — a per-line ``default`` in tmux_chat
    contradicted the prefer-profiled-sibling rule right here, so the launch
    door could attribute a wrapper pane to ``default`` while injection here
    attributed the same pane to its real profile. When the two disagree,
    THIS is the one that wins: every consumer resolves panes through it.
    """
    fallback: tuple[str, str] | None = None
    for cmd in cmds:
        cmd = _argv_as_command_line(cmd)
        if "hermes" not in cmd or _CHAT_MARK not in f" {cmd}":
            continue
        if _GATEWAY_MARK in cmd:
            continue
        m = PROFILE_FLAG_RE.search(cmd)
        if m:
            return m.group(1), cmd
        if fallback is None:
            fallback = (DEFAULT_PROFILE, cmd)
    return fallback


def pane_chat_profile(cmds) -> str | None:
    """The profile a set of command lines resolves to, or None.

    One-liner over :func:`pane_chat_command` for consumers that only need the
    profile (the pane attribution), not the line that justified it. Same rule,
    so the launch door and the injection path can never disagree about which
    profile a pane belongs to.
    """
    hit = pane_chat_command(cmds)
    return hit[0] if hit else None


def profile_flag(cmdline: str) -> str | None:
    """The profile a LAUNCH command line names via ``-p/--profile``.

    Not a pane matcher — this makes no chat/gateway judgement; it reads the
    flag off an argv we are about to exec (tmux_chat.target_profile). It lives
    here so the flag pattern itself has exactly one compiled copy: two copies
    of a pattern drift exactly like two copies of a predicate did (GAP-C-3).
    """
    m = PROFILE_FLAG_RE.search(cmdline)
    return m.group(1) if m else None


def hermes_panes() -> list[dict]:
    """Every tmux pane running a Hermes REPL chat, with its profile.

    Excludes gateway/serve processes (their command lines can also carry
    'chat'); a pane running ``hermes -p X chat`` is the operator's REPL. The
    profile comes from the pane line that actually names one, so a pane whose
    first process is a launcher wrapper still resolves to its real profile
    (:func:`pane_chat_command`).
    """
    try:
        out = run_tmux("list-panes", "-a", "-F",
                       "#{pane_id}\t#{session_name}:#{window_index}.#{pane_index}"
                       "\t#{pane_tty}")
    except InjectError as exc:
        # "no tmux here" is an empty answer, not a crash (a host with no tmux
        # must not make a waker tick explode). A REFUSAL to pick between two
        # live servers is not an empty answer: swallowing it is exactly how a
        # transport problem reappears as the misleading "found: none".
        if exc.kind in ("ambiguous", "ambiguous_server"):
            raise
        return []
    panes = []
    for line in out.splitlines():
        try:
            pane_id, target, tty = line.split("\t")
        except ValueError:
            continue
        hit = pane_chat_command(run_ps(tty).splitlines())
        if hit:
            panes.append({"pane": pane_id, "target": target, "tty": tty,
                          "profile": hit[0], "cmd": hit[1]})
    return panes


def screen(pane: str, lines: int = 60) -> str:
    return run_tmux("capture-pane", "-p", "-t", pane, "-S", f"-{lines}")


def busy_from_screen(text: str) -> bool:
    """True when the last non-empty lines of a captured screen carry a
    busy prompt marker. One rule, shared by :func:`is_busy` and
    :func:`plan_pane` so the two can never disagree about what busy means.

    A screen with NOTHING on it is not an idle pane, it is a read that did
    not see a screen, and it REFUSES (kind ``unreadable``) instead of
    answering idle. That fail-open was the same defect in a second shape:
    an ``idle`` verdict is what the caller acts on — ``auto`` resolves idle
    to ``plain``, i.e. the one mode that interrupts a running turn — so
    blindness may never be rendered as a verdict (t_402507aa). A caller that
    wants blindness to be survivable catches it (as
    ``hscc_daemon.stream_silence`` already does, where a failed read is
    already UNKNOWN).
    """
    tail = [l for l in text.splitlines() if l.strip()]
    if not tail:
        raise InjectError(
            "unreadable",
            "capture-pane returned nothing — cannot tell busy from idle; "
            "not reporting idle (an idle verdict is what turns an auto "
            "inject into an interrupting plain send)")
    return any(mark in l for l in tail[-4:] for mark in BUSY_MARKS)


def is_busy(pane: str) -> bool:
    """True while the pane's last lines show the busy prompt marker."""
    return busy_from_screen(screen(pane, 12))


def last_reply(text: str) -> str:
    """The most recent assistant reply box's body, best effort."""
    lines = text.splitlines()
    starts = [i for i, l in enumerate(lines) if REPLY_BOX in l]
    if not starts:
        return ""
    body = []
    for l in lines[starts[-1] + 1:]:
        if l.lstrip().startswith("╰"):
            break
        body.append(l.strip("│ ").rstrip())
    return "\n".join(body).strip()


def resolve_pane(profile: str, panes: list[dict] | None = None,
                 pane_override: str | None = None) -> dict:
    """Exactly-one pane for ``profile``, or InjectError. Never guess."""
    if panes is None:
        panes = hermes_panes()
    if pane_override:
        match = [p for p in panes if pane_override in (p["pane"], p["target"])]
    else:
        match = [p for p in panes if p["profile"] == profile]
    if len(match) != 1:
        found = ", ".join(f"{p['profile']}@{p['target']}" for p in panes) or "none"
        kind = "no_panes" if not match else "ambiguous"
        why = "no" if not match else f"{len(match)}"
        raise InjectError(
            kind,
            f"{why} tmux pane running a Hermes REPL for profile {profile!r} "
            f"(found: {found}).")
    return match[0]


# --------------------------------------------------------------------------- #
# Planning — the dry-run / preview path (sends nothing)
# --------------------------------------------------------------------------- #

def plan_pane(pane: dict, mode: str = "auto", busy_fn=None,
              state_fn=None, screen_fn=None) -> dict:
    """Decide how a message WOULD go to an already-resolved pane. Sends nothing.

    One shared decision for the dry-run path and the real delivery: the pane's
    program state, busy state, the resolved mode and the verb prefix are
    computed here and nowhere else, so a preview can never disagree with what
    delivery does. Raises InjectError on a bad mode (pane resolution errors
    come from :func:`resolve_pane` / :func:`plan`).

    Plan: {pane, target, profile, busy, mode, verb, interrupts,
    program_state, refuse, refuse_reason}. The program-state decision is:
    the 7501 reader answers (``state_fn``), otherwise the SCREEN-SCRAPE
    gate answers (:func:`read_screen_state` — the reader that exists
    today), and only when both say "no state" does the plan carry None and
    delivery proceed as before block-awareness.

    ``state_fn(pane_id, target)`` overrides the 7501 reader;
    ``screen_fn(pane_id)`` overrides the scrape's pane capture (tests feed
    real-pane fixtures through it). A reader or capture that RAISES is one
    that failed: the plan treats it as "no state" (None) rather than
    invent a refusal or break a delivery path that works today.
    """
    state_fn = state_fn or read_program_state
    try:
        state = state_fn(pane["pane"], pane["target"])
    except Exception:
        state = None
    if state is None:
        # No 7501 mirror — the screen-scrape gate is authoritative TODAY.
        try:
            state = read_screen_state(pane["pane"], screen_fn=screen_fn)
        except Exception:
            state = None
    refuse = program_state_blocks(state)
    busy_fn = busy_fn or is_busy
    if refuse:
        # The refusal is ALREADY decided by the pane's state, so a busy read
        # that fails may not replace it. t_402507aa made a blind capture raise
        # instead of answering idle, and without this the reason a caller of a
        # dialog pane gets would be the blindness, not the dialog — i.e. the
        # 12-04 gate would be reported as a capture problem. Busy only picks
        # the verb here, and no verb is going anywhere.
        try:
            busy = bool(busy_fn(pane["pane"]))
        except Exception:
            busy = False
    else:
        busy = bool(busy_fn(pane["pane"]))
    eff = resolve_mode(mode, busy)
    plan = {"pane": pane["pane"], "target": pane["target"],
            "profile": pane["profile"], "busy": busy, "mode": eff,
            "verb": VERB_PREFIX[eff],
            # The one combination that cuts off a running turn: an explicit
            # no-verb send while busy. A human-readable target must say so.
            "interrupts": eff == "plain" and busy,
            "program_state": state, "refuse": refuse, "refuse_reason": ""}
    if refuse:
        plan["refuse_reason"] = (
            f"pane {pane['target']} is {state} — a dialog is waiting for "
            "keystrokes, and an injected message would ANSWER it (the "
            "2026-12-04 incident); type into the pane yourself or clear the "
            "dialog first")
    return plan


def plan(profile: str, mode: str = "auto",
         pane_override: str | None = None, busy_fn=None,
         state_fn=None, screen_fn=None) -> dict:
    """Resolve + plan for ``profile`` without touching the pane.

    Raises InjectError exactly as :func:`inject` does for a bad mode, no pane
    or an ambiguous pane — never sends, so it is what ``--dry-run`` renders and
    what a CLI verb can print as a receipt without duplicating pane logic. A
    bad mode is refused BEFORE any pane work, matching :func:`deliver`.
    """
    normalize_mode(mode)      # refuse up front, before touching any pane
    pane = resolve_pane(profile, pane_override=pane_override)
    return plan_pane(pane, mode=mode, busy_fn=busy_fn, state_fn=state_fn,
                     screen_fn=screen_fn)


def format_plan(p: dict) -> str:
    """The reference tool's one-line target rendering of a plan."""
    line = (f"target: {p['profile']} @ {p['target']} "
            f"({'busy' if p['busy'] else 'idle'}) -> {p['mode']}")
    state = p.get("program_state")
    if state:
        line += f" [state: {state}]"
    if p.get("interrupts"):
        line += " (interrupts the running turn)"
    if p.get("refuse"):
        line += " — REFUSED: " + str(p.get("refuse_reason") or
                                     "a dialog is open on the pane")
    return line


# --------------------------------------------------------------------------- #
# Delivery
# --------------------------------------------------------------------------- #

def paste(pane: str, text: str) -> None:
    """Bracketed-paste ``text`` into ``pane`` (multi-line stays ONE message)."""
    buf = f"hscc-inject-{uuid.uuid4().hex[:8]}"
    run_tmux("load-buffer", "-b", buf, "-", input_text=text)
    # -p: bracketed paste; -d: delete the buffer so nothing lingers in tmux.
    run_tmux("paste-buffer", "-p", "-d", "-b", buf, "-t", pane)


def deliver(pane: dict, text: str, mode: str = "auto",
            sleep_fn=time.sleep, dry_run: bool = False,
            busy_fn=None, state_fn=None, screen_fn=None) -> dict:
    """Deliver to an ALREADY-RESOLVED pane dict (no re-discovery).

    Splits resolve from delivery so callers that resolved the pane earlier
    (e.g. the WS endpoint, which discovers synchronously to decide the
    routing path) deliver without a second round of pane discovery and
    without re-checking ambiguity. Raises InjectError on empty text, bad
    mode, a BLOCKED pane (kind ``blocked`` — see :func:`plan_pane`), or
    tmux failure.

    ``dry_run=True`` decides and returns but sends NOTHING: no ``send-keys``,
    no buffer, no Enter. Input validation still applies, so a dry run of an
    empty message or a bad mode refuses exactly as a real send would.

    Receipt: {pane, target, profile, busy, mode, verb, interrupts,
    program_state, refuse, refuse_reason, sent_text}.
    A dry-run receipt adds {dry_run: True, text, chars}. A refused REAL send
    raises before any tmux call; a refused DRY RUN returns with
    ``refuse: True`` (a preview never raises on runtime pane state, exactly
    as busy/interrupts are previewed rather than raised).
    """
    normalize_mode(mode)      # bad mode refuses BEFORE any pane work
    if not text or not text.strip():
        raise InjectError("empty", "empty message")
    text = text.rstrip("\n")
    decision = plan_pane(pane, mode=mode, busy_fn=busy_fn, state_fn=state_fn,
                         screen_fn=screen_fn)
    if decision["refuse"] and not dry_run:
        raise InjectError("blocked", decision["refuse_reason"])
    if dry_run:
        return {**decision, "dry_run": True, "text": text, "chars": len(text)}
    prefix = decision["verb"]
    if prefix:
        run_tmux("send-keys", "-t", pane["pane"], "-l", prefix)
    paste(pane["pane"], text)
    sleep_fn(0.5)
    run_tmux("send-keys", "-t", pane["pane"], "Enter")
    return {**decision, "sent_text": (prefix + text) if prefix else text}


def inject(profile: str, text: str, mode: str = "auto",
           pane_override: str | None = None,
           sleep_fn=time.sleep, dry_run: bool = False,
           state_fn=None, screen_fn=None) -> dict:
    """Deliver ``text`` to the profile's REPL pane. Returns a receipt dict.

    ``mode``: auto (plain if idle, /queue add if busy — NEVER interrupts a
    running turn), or explicit plain/queue/steer (``interrupt`` accepted as the
    legacy name of ``plain``). ``dry_run=True`` resolves the pane, reports the
    target / busy state / program state / chosen verb and sends nothing.
    Raises InjectError on no/ambiguous pane, empty text, bad mode, a BLOCKED
    pane (kind ``blocked`` — a dialog is open, the 12-04 gate), or tmux
    failure.
    """
    pane = resolve_pane(profile, pane_override=pane_override)
    return deliver(pane, text, mode=mode, sleep_fn=sleep_fn, dry_run=dry_run,
                   state_fn=state_fn, screen_fn=screen_fn)


def wait_for_reply(pane: str, before: str, timeout: float = 900.0,
                   poll: float = 3.0, sleep_fn=time.sleep,
                   busy_fn=None, screen_fn=None) -> str | None:
    """Best-effort reply capture: screen changed AND no longer busy.

    Returns the reply text, or None on timeout. (Reference tool semantics:
    --wait is best effort; screen(screen) is the truth.)
    """
    busy_fn = busy_fn or is_busy
    screen_fn = screen_fn or screen
    deadline = time.time() + timeout
    sleep_fn(3)
    while time.time() < deadline:
        now = screen_fn(pane, 200)
        if now != before and not busy_fn(pane):
            return last_reply(now)
        sleep_fn(poll)
    return None
