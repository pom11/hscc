"""t_402507aa — ``inject --dry-run`` may never report IDLE at a busy pane.

The reviewer's report was ``inject --dry-run`` going IDLE during a
compaction. Reproduced against this repo's OWN real-pane captures
(``tests/fixtures/repl_inject_panels/``, captured 2026-12-12):
``busy_midturn.txt`` is a live 1.0.2 REPL mid-turn, and the only marker
``busy_from_screen`` knew was ``msg=interrupt`` — a string that appears
NOWHERE in that capture, because 1.0.2's default ``cli.modern`` layout
renders 'type to redirect this turn · Tab queues it for after' + an
'enter interrupt · tab queue · ctrl+c stop' footer instead. So the pane
that was mid-turn read IDLE, ``auto`` resolved to ``plain``, and the
``--dry-run`` receipt confidently printed ``(idle) -> plain`` for the one
combination that CUTS OFF a running turn.

Three postures are pinned here, in the order the defect has them:
  1. BUSY VOCABULARY — every render that means "running" is in
     :data:`repl_inject.BUSY_MARKS`, and the real captures decide, not a
     hand-written string;
  2. NO IDLE VERDICT FROM BLINDNESS — a capture with nothing on it is an
     ``unreadable`` REFUSAL, never a verdict a caller can act on;
  3. NO UNBOUNDED CALL — every tmux/ps call is bounded, so a wedged server
     is a named refusal rather than a process that sits there printing
     nothing (the "hangs" half of the same report).

Hermetic throughout: the fixtures are FILES, the tmux seams are stubbed, so
no case here can list or type into a live pane.
"""

import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import repl_inject
from repl_inject import InjectError

FIXDIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                      "fixtures", "repl_inject_panels")


def capture(name):
    """One real-pane fixture, verbatim."""
    with open(os.path.join(FIXDIR, name), encoding="utf-8") as fh:
        return fh.read()


# --------------------------------------------------------------------------- #
# 1. THE BUSY VOCABULARY — decided by the real captures
# --------------------------------------------------------------------------- #

def test_real_midturn_capture_is_busy_not_idle():
    """THE regression. A live 1.0.2 REPL, mid-turn: busy.

    Before the fix this read False, which is the whole defect: the dry-run
    of that pane printed ``(idle) -> plain``.
    """
    assert repl_inject.busy_from_screen(capture("busy_midturn.txt")) is True


def test_real_idle_capture_stays_idle():
    """The negative control the vocabulary has to survive: a clean idle
    operator REPL (a finished answer, a prompt, the model/ctx footer) must
    not be pushed into busy by the new markers — every one of them is
    absent from this capture."""
    text = capture("idle_clean.txt")
    assert repl_inject.busy_from_screen(text) is False


def test_dialog_captures_do_not_newly_read_busy():
    """The two dialog captures stay in the gate's lane, not the busy one.

    They are refused by the screen-scrape dialog gate, and this pins that
    the widened busy vocabulary did not silently change what they read as
    busy (a dialog's placeholder row is its own thing).
    """
    for name in ("clarify_dialog.txt", "slash_confirm_dialog.txt"):
        assert repl_inject.busy_from_screen(capture(name)) is False


def test_shipped_marker_was_the_whole_problem():
    """The measurement behind the fix, kept honest.

    ``msg=interrupt`` is not merely outside the last-4 window of the busy
    capture — it is in none of it. If a locale change ever puts it back,
    this test says so and the widened table still covers the pane.
    """
    text = capture("busy_midturn.txt")
    assert repl_inject.BUSY_MARK not in text
    assert repl_inject.BUSY_MARKS[0] == repl_inject.BUSY_MARK


def test_busy_marker_far_above_the_tail_is_still_idle():
    """The 4-non-empty-line window is unchanged for the NEW markers too.

    Widening the vocabulary must not widen the SCOPE: a busy prompt a
    pane scrolled past is history, exactly as the pre-existing
    ``msg=interrupt`` rule already ruled it.
    """
    stale = "type to redirect this turn\n" + "\n".join(
        f"scrollback line {i}" for i in range(10))
    assert repl_inject.busy_from_screen(stale) is False


# --- the compaction render itself ------------------------------------------- #
# Derived from Hermes' OWN render code, not invented, because a compaction
# panel could not be captured on this host without a provider round-trip:
#   cli_session_mixin  — `with self._busy_command(t("cli.session
#                        compress_busy"), blocks_input=False)`
#   cli_stream_mixin   — `_busy_command` _cprint()s f"⏳ {status}" AND sets
#                        _command_running/_command_status
#   cli_tui_mixin      — while _command_running the placeholder is
#                        f"{spinner_frame} {status}" and the hint is
#                        t("cli.stream.hint_command_running") =
#                        "{frame} command in progress · {detail}"
# That is the state the card reported; a real capture is tracked as follow-up.

def test_command_running_compaction_render_is_busy():
    """A manual ``/compress`` in flight reads BUSY, so ``auto`` queues."""
    pane = ("⏳ Compressing context...\n"
            "────────────────────────────────────────\n"
            "⠋ Compressing context...\n"
            "☤ probe-model · ctx -- · ⠋ command in progress · "
            "input stays active; Enter queues\n")
    assert repl_inject.busy_from_screen(pane) is True


def test_finished_command_line_left_on_screen_is_not_busy():
    """The persisted half of that render must NOT read busy.

    ``_busy_command`` _cprint()s its status into the OUTPUT, where the line
    stays after the command ends; the live half is the hint/placeholder
    rows, which disappear. Matching the printed line would make every
    post-compaction pane busy forever.
    """
    pane = ("⏳ Compressing context...\n"
            "🗜️  Compressed 128 messages.\n"
            "────────────────────────────────────────\n"
            "probe-orch ❯ \n")
    assert repl_inject.busy_from_screen(pane) is False


# --------------------------------------------------------------------------- #
# 2. THE SURFACE: --dry-run completes a verdict, or refuses WITH REASON
# --------------------------------------------------------------------------- #

class _FakeTmux:
    """Records tmux argv; returns one canned screen for capture-pane."""

    def __init__(self, screen_text, panes):
        self.calls = []
        self.screen_text = screen_text
        self.panes = panes

    def __call__(self, *args, input_text=None):
        self.calls.append((args, input_text))
        if args[0] == "list-panes":
            return self.panes
        if args[0] == "capture-pane":
            return self.screen_text
        return ""


PANE = "%1\ts1:0.0\t/dev/ttys003"
PS_HERMES = "/Users/hscc-fixture/.hermes/bin/hermes -p probe-orch chat\n"


@pytest.fixture
def surface(monkeypatch):
    """tmux + ps seams over ONE pane, nothing else stubbed.

    ``is_busy`` is deliberately NOT stubbed anywhere in this module: every
    case here goes through the real read, which is the only way a
    screen-vocabulary defect can stay dead.
    """
    def build(screen_text):
        fake = _FakeTmux(screen_text, PANE)
        monkeypatch.setattr(repl_inject, "run_tmux", fake)
        monkeypatch.setattr(repl_inject, "run_ps", lambda tty: PS_HERMES)
        monkeypatch.setattr(repl_inject, "TMUX_BIN", "repl-inject-fake-tmux")
        monkeypatch.setenv("TMUX", "/fake/socket,1,0")   # no socket discovery
        return fake
    return build


def test_dry_run_of_a_busy_real_capture_completes_a_busy_verdict(surface):
    """The card's DoD, at the verb's own surface.

    ``--dry-run`` against a mid-turn pane: a DETERMINISTIC busy verdict
    (mode resolved, receipt complete), and still no write — the whole
    dry-run contract is one read-only capture per scan.
    """
    fake = surface(capture("busy_midturn.txt"))
    receipt = repl_inject.inject("probe-orch", "hello", dry_run=True)
    assert receipt["busy"] is True
    assert receipt["mode"] == "queue"          # auto never interrupts a turn
    assert receipt["interrupts"] is False
    assert receipt["dry_run"] is True
    assert all(args[0] == "capture-pane" or args[0] == "list-panes"
               for (args, _) in fake.calls), fake.calls
    assert not [c for c in fake.calls if c[0][0] in
                ("send-keys", "load-buffer", "paste-buffer")]
    line = repl_inject.format_plan(receipt)
    assert line.startswith("target: probe-orch @ s1:0.0 (busy) -> queue")


def test_dry_run_of_an_idle_real_capture_still_says_idle(surface):
    """The fix is not "assume busy": the idle capture still gets its
    (idle) -> plain verdict, which is what makes the busy verdict mean
    something."""
    surface(capture("idle_clean.txt"))
    receipt = repl_inject.inject("probe-orch", "hello", dry_run=True)
    assert receipt["busy"] is False and receipt["mode"] == "plain"


def test_dry_run_of_an_unreadable_pane_refuses_with_a_reason(surface):
    """Never an idle verdict out of a read that saw nothing.

    A refusal, with the reason readable on the error, is the alternative
    the card asked for: the caller gets a NAMED state instead of a verdict
    it would act on by interrupting.
    """
    fake = surface("")
    with pytest.raises(InjectError) as ei:
        repl_inject.inject("probe-orch", "hello", dry_run=True)
    assert ei.value.kind == "unreadable"
    assert "not reporting idle" in ei.value.message
    assert not [c for c in fake.calls if c[0][0] in
                ("send-keys", "load-buffer", "paste-buffer")]


def test_unreadable_refusal_carries_to_a_real_send_too(surface):
    """Same read, same rule: the send path raises before any write."""
    fake = surface("   \n\t\n")
    with pytest.raises(InjectError) as ei:
        repl_inject.inject("probe-orch", "hello", sleep_fn=lambda s: None)
    assert ei.value.kind == "unreadable"
    assert not [c for c in fake.calls if c[0][0] in
                ("send-keys", "load-buffer", "paste-buffer")]


def test_a_dialog_keeps_its_reason_when_the_busy_read_is_blind(surface):
    """A refusal the pane's DIALOG owns is never re-labelled as blindness.

    The interaction this card introduced: a blocked pane used to answer
    whatever the busy read said, and the blind read now raises. The 12-04
    gate's reason is the thing a caller must get — a dialog waiting is a
    different fact from a capture that saw nothing — so the state gate wins
    the ordering, and the read failure cannot pre-empt it.
    """
    surface("")                          # blind capture
    with pytest.raises(InjectError) as ei:
        repl_inject.inject("probe-orch", "hi",
                           state_fn=lambda pid, tgt: "blocked-on-question")
    assert ei.value.kind == "blocked"
    assert "dialog" in ei.value.message


def test_dry_run_of_a_blocked_blind_pane_previews_the_dialog(surface):
    """Same ordering on the preview: the refusal is the verdict shown."""
    surface("")
    r = repl_inject.inject("probe-orch", "hi", dry_run=True,
                           state_fn=lambda pid, tgt: "blocked-on-approval")
    assert r["refuse"] is True
    assert r["program_state"] == "blocked-on-approval"
    line = repl_inject.format_plan(r)
    assert "REFUSED" in line and "[state: blocked-on-approval]" in line


# --------------------------------------------------------------------------- #
# 3. NO UNBOUNDED CALL
# --------------------------------------------------------------------------- #

def test_every_tmux_call_carries_the_timeout(monkeypatch):
    """The dry-run path had no time bound on a tmux exec at all.

    Pinned at the ONE exec seam: whatever argv a call has, it reaches
    ``subprocess.run`` with the module's budget, so a server that stops
    answering produces a ``tmux`` refusal. Reads AND writes — a wedged
    ``send-keys`` would otherwise strand a delivery mid-keystroke.
    """
    seen = []

    def recorder(argv, input=None, capture_output=None, text=None,
                 timeout=None):
        seen.append((argv, timeout))

        class Done:
            returncode, stdout, stderr = 0, "", ""
        return Done()

    monkeypatch.setattr(repl_inject.subprocess, "run", recorder)
    monkeypatch.setattr(repl_inject, "TMUX_BIN", "repl-inject-fake-tmux")
    monkeypatch.setenv("TMUX", "/fake/socket,1,0")

    repl_inject.run_tmux("capture-pane", "-p", "-t", "%1")
    repl_inject.run_tmux("send-keys", "-t", "%1", "Enter")
    repl_inject.run_tmux("load-buffer", "-", input_text="x")

    assert len(seen) == 3
    for argv, timeout in seen:
        assert timeout == repl_inject.TMUX_CALL_TIMEOUT_S, argv
        assert timeout > 0, argv


def test_a_wedged_ps_refuses_by_name(monkeypatch):
    """The discovery half of the path (`ps -t`) was unbounded too."""
    def timeout(*a, **k):
        raise subprocess.TimeoutExpired(a[0], repl_inject.TMUX_CALL_TIMEOUT_S)

    monkeypatch.setattr(repl_inject.subprocess, "run", timeout)
    # The hermeticity guard is an IDENTITY check (a test that owns the seam
    # replaces it); moving _ORIG_RUN_PS is exactly that, so the real body runs
    # against a subprocess seam that never answers.
    monkeypatch.setattr(repl_inject, "_ORIG_RUN_PS", lambda tty: "")
    with pytest.raises(InjectError) as ei:
        repl_inject.run_ps("/dev/ttys003")
    assert ei.value.kind == "tmux"
    assert "timed out" in ei.value.message
