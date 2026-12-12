"""Screen-scrape dialog gate for repl_inject (t_357a7cd6 — the #946 fixup).

While the 7501 mirror seam returns None (every host today), the SCREEN-
SCRAPE reader is the gate that answers: a pane whose BOTTOM shows a 1.0.2
dialog REFUSES injection with InjectError kind ``blocked``; a clean pane
injects as before. Every fixture under fixtures/repl_inject_panels/ is a
real ``capture-pane -p -J -S -40`` of a real pane (scrubbed; see that
dir's README), so these tests pin the shipped reader against the shapes
it meets in the field, one marker class at a time:

  * clarify_dialog.txt       -> refuse, blocked-on-question
  * slash_confirm_dialog.txt -> refuse, blocked-on-question
  * idle_clean.txt           -> no state, delivery proceeds
  * busy_midturn.txt         -> no state, delivery proceeds (busy is the
                                mode resolver's business, not the gate's)
  * APPROVAL_PANEL (render-contract rows, see its note) -> refuse,
    blocked-on-approval — the one class without a real-pane capture yet.

The stale-scrollback scope rule is pinned two ways: a STRUCTURAL test of
the window edge, and an end-to-end test that splices approval rows ABOVE
the dialog region of a real idle-pane capture and must NOT refuse.
The STRUCTURAL anchor is pinned the same way the scope rule is: a marker
only refuses INSIDE a complete drawn panel (╭…╮ / │… / ╰…╯ — the shape
the real-pane fixtures show); prose on a clean pane that merely QUOTES
'Allow once' & co. must NOT refuse, and neither may a stray framed row
or an unclosed panel.

Plus the fail-open rules: a capture that RAISES reads as no state, and a
refused delivery performs zero mutating tmux calls.
"""

import io
import os

import pytest

import repl_inject
from repl_inject import InjectError

HERE = os.path.dirname(__file__)
FIXDIR = os.path.join(HERE, "fixtures", "repl_inject_panels")


def fixture(name):
    with io.open(os.path.join(FIXDIR, name), encoding="utf-8") as f:
        return f.read()


# Approval-class panel rows SYNTHESIZED from the 1.0.2 renderer
# (cli_tui_mixin._get_approval_display_fragments + locales/en.yaml
# cli.tui.approval_*). WHY SYNTHETIC FOR THIS ONE CLASS: every throwaway
# reproduction attempt on 2026-12-12 ended with the smart-approval Guardian
# auto-approving the requested command before a panel could render (it
# correctly judged each synthetic scratch deletion benign) — a REAL pane
# with a live approval dialog is still needed to replace this (LEFT
# item, t_357a7cd6). The QUESTION class needed no such workaround:
# clarify and slash-confirm reproduce on demand and ship as real captures.
APPROVAL_PANEL = (
    "╭────────────────────────────────────────────────────────╮\n"
    "│ ⚠️  Dangerous Command                                       │\n"
    "│                                                            │\n"
    "│ rm -rf ./some/dir                                        │\n"
    "│                                                            │\n"
    "│ ❯ 1. Allow once                                            │\n"
    "│   2. Allow for this session                                │\n"
    "│   3. Add to permanent allowlist                            │\n"
    "│   4. Deny                                                  │\n"
    "│                                                            │\n"
    "│ ↑/↓ to select, Enter to confirm                            │\n"
    "╰────────────────────────────────────────────────────────╯\n"
    "──────────────────────────────────────────────────────────\n"
    "❯ \n")


PANE = {"pane": "%1", "target": "s1:0.0", "tty": "/dev/ttys003",
        "profile": "probe-orch", "cmd": "hermes -p probe-orch chat"}


class FakeTmux:
    """run_tmux double: every call recorded; capture-pane returns the feed."""

    def __init__(self, capture=""):
        self.capture = capture
        self.calls = []

    def __call__(self, *args, input_text=None):
        self.calls.append((args, input_text))
        if args[:1] == ("capture-pane",):
            return self.capture
        return ""

    def mutating(self):
        return [c for c in self.calls
                if c[0][:1] in (("send-keys",), ("paste-buffer",),
                                ("load-buffer",))]


@pytest.fixture
def fake(monkeypatch):
    ft = FakeTmux()
    monkeypatch.setattr(repl_inject, "run_tmux", ft)
    monkeypatch.setattr(repl_inject, "run_ps", lambda tty: "")
    return ft


def _feed(fake, text):
    """Make every capture-pane answer with `text` (the fixture)."""
    fake.capture = text


# --------------------------------------------------------------------------- #
# the reader — a fixture pane in, a canonical state (or None) out
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("name,want", [
    ("clarify_dialog.txt", "blocked-on-question"),
    ("slash_confirm_dialog.txt", "blocked-on-question"),
    ("idle_clean.txt", None),
    ("busy_midturn.txt", None),
])
def test_reader_decision_table_on_real_panes(name, want):
    assert repl_inject.screen_state_from_text(fixture(name)) == want


@pytest.mark.parametrize("name,want", [
    ("clarify_dialog.txt", "blocked-on-question"),
    ("idle_clean.txt", None),
])
def test_read_screen_state_captures_the_reviewer_pinned_shape(
        name, want, fake):
    """The real capture call is exactly capture-pane -p -J -t <pane> -S -40."""
    _feed(fake, fixture(name))
    assert repl_inject.read_screen_state("%1") == want
    cap = [c for c in fake.calls if c[0][:1] == ("capture-pane",)]
    assert len(cap) == 1
    args = cap[0][0]
    assert args[:3] == ("capture-pane", "-p", "-J")
    assert args[args.index("-t") + 1] == "%1"
    assert args[args.index("-S") + 1] == f"-{repl_inject.SCRAPE_CAPTURE_LINES}"


def test_capture_failure_reads_as_no_state(fake):
    """A capture that RAISES is a reader that failed — fail-open (None)."""
    def boom(*a, **k):
        raise InjectError("tmux", "no server")
    fake.capture = None  # unused; the seam itself explodes
    monkey = boom
    # run_screen_state must swallow it, exactly like the 7501 reader.
    assert repl_inject.read_screen_state("%1", screen_fn=monkey) is None


def test_reader_is_bottom_scoped_by_construction():
    """A PANEL in the dialog region counts; one above the window's top
    edge does not. The rows are a complete minimal panel — under the
    structural rule a bare marker row is no longer a refusal anywhere,
    so the edge must be pinned with the shape that DOES refuse."""
    n = repl_inject.SCRAPE_BOTTOM_LINES
    panel = ["╭────────────────────────╮",
             "│ ❯ 1. Allow once          │",
             "╰────────────────────────╯"]
    above = panel + [f"l{i}" for i in range(n + 5)]
    assert repl_inject.screen_state_from_text("\n".join(above)) is None
    at_edge = [f"l{i}" for i in range(n - 3)] + panel
    assert repl_inject.screen_state_from_text(
        "\n".join(at_edge)) == "blocked-on-approval"


# --------------------------------------------------------------------------- #
# the structural anchor — prose QUOTING a marker never refuses (t_3b50de19)
# --------------------------------------------------------------------------- #

# All four shipped markers, quoted as words inside ordinary sentences —
# the realistic false-positive: a printed instruction, a review note, or a
# pasted session summary on an otherwise CLEAN pane.
PROSE_QUOTES = (
    "Per the review, a bare match on 'Allow once' false-refuses when a\n"
    "pane merely quotes the words. The approval title is 'Dangerous\n"
    "Command'; the clarify panel says 'needs your input' and the\n"
    "slash-confirm footer says 'Type 1/2/3 or use ↑/↓ then Enter'.\n"
)


def test_prose_quoting_markers_on_a_clean_pane_does_not_refuse():
    text = fixture("idle_clean.txt").rstrip("\n") + "\n" + PROSE_QUOTES
    assert repl_inject.screen_state_from_text(text) is None


def test_prose_quoting_markers_delivers_end_to_end(fake):
    """The gate half: the same pane plan proceeds and delivery sends."""
    text = fixture("idle_clean.txt").rstrip("\n") + "\n" + PROSE_QUOTES
    _feed(fake, text)
    plan = repl_inject.plan_pane(PANE, "auto", busy_fn=_idle_busy(None),
                                screen_fn=lambda pane: text)
    assert plan["program_state"] is None
    assert plan["refuse"] is False


def test_marker_on_a_stray_framed_row_without_a_panel_does_not_refuse():
    """One `│…│` row quoting a marker is NOT a panel — the frame must
    come with its top and bottom borders. Pins that the anchor is the
    PANEL, not the border glyph."""
    text = (fixture("idle_clean.txt").rstrip("\n") + "\n"
            "│ (yesterday's run printed 'Allow once' here) │\n")
    assert repl_inject.screen_state_from_text(text) is None


def test_unclosed_panel_does_not_refuse():
    """Top border + framed rows but NO bottom border = never completed
    on screen — reads as no state (fail-open, like every other gap)."""
    text = (fixture("idle_clean.txt").rstrip("\n") + "\n"
            "╭────────────────────────╮\n"
            "│ ❯ 1. Allow once          │\n")
    assert repl_inject.screen_state_from_text(text) is None


def test_approval_markers_match_the_102_render_shape():
    """Approval-class rows SYNTHESIZED from the 1.0.2 renderer's own rows
    (cli_tui_mixin._get_approval_display_fragments: title row
    '⚠️  Dangerous Command' + numbered choice rows '… Allow once'). No
    real-pane approval fixture exists yet — this host's smart-approval
    gate auto-approved every throwaway reproduction attempt — so the
    approval CLASS is pinned here by its render contract and stays
    reviewer-watchable until a live dialog can be captured.
    """
    panel = (
        "╭────────────────────────────────────────────────────────╮\n"
        "│ ⚠️  Dangerous Command                                       │\n"
        "│                                                            │\n"
        "│ rm -rf ./some/dir                                        │\n"
        "│                                                            │\n"
        "│ ❯ 1. Allow once                                            │\n"
        "│   2. Allow for this session                                │\n"
        "│   3. Add to permanent allowlist                            │\n"
        "│   4. Deny                                                  │\n"
        "│                                                            │\n"
        "│ ↑/↓ to select, Enter to confirm                            │\n"
        "╰────────────────────────────────────────────────────────╯\n"
        "──────────────────────────────────────────────────────────\n"
        "❯ \n")
    assert repl_inject.screen_state_from_text(
        panel) == "blocked-on-approval"
    # every approval-class marker in the table is a real 1.0.2 render row
    apr = [m for m, s in repl_inject.SCREEN_MARKERS
           if s == "blocked-on-approval"]
    assert all(any(m in l for l in panel.splitlines()) for m in apr)


# --------------------------------------------------------------------------- #
# the gate — plan_pane / deliver wire the scrape as TODAY's authority
# --------------------------------------------------------------------------- #

def _idle_busy(fake):
    """busy_fn pinned idle so the plan's busy capture never re-feeds."""
    return lambda pane: False


def test_approval_panel_refuses_plan():
    plan = repl_inject.plan_pane(PANE, "auto", busy_fn=_idle_busy(None),
                                 screen_fn=lambda pane: APPROVAL_PANEL)
    assert plan["program_state"] == "blocked-on-approval"
    assert plan["refuse"] is True
    assert "blocked-on-approval" in plan["refuse_reason"]


def test_question_fixtures_refuse_plan():
    for name in ("clarify_dialog.txt", "slash_confirm_dialog.txt"):
        plan = repl_inject.plan_pane(PANE, "auto", busy_fn=_idle_busy(None),
                                     screen_fn=lambda pane, n=name:
                                     fixture(n))
        assert plan["program_state"] == "blocked-on-question"
        assert plan["refuse"] is True


def test_clean_and_busy_panes_proceed(fake):
    for name in ("idle_clean.txt", "busy_midturn.txt"):
        _feed(fake, fixture(name))
        plan = repl_inject.plan_pane(PANE, "auto", busy_fn=_idle_busy(None),
                                     screen_fn=lambda pane, n=name:
                                     fixture(n))
        assert plan["program_state"] is None
        assert plan["refuse"] is False


def test_stale_scrollback_marker_does_not_refuse_delivery(fake):
    """The reviewer's scope rule end-to-end: a marker that scrolled ABOVE
    the dialog region, on an otherwise CLEAN real pane, must not refuse.

    This is the real-pane half of the rule; the exact boundary is pinned
    structurally by test_reader_is_bottom_scoped_by_construction."""
    clean = fixture("idle_clean.txt")
    stale = ("│ ⚠️  Dangerous Command                                       │\n"
             "│ rm -rf ./gone                                               │\n"
             "│ ❯ 1. Allow once                                              │\n"
             "╰──────────────────────────────────────────────────────────────╯\n"
             "   (dialog dismissed an hour ago — scrolled out of view)\n\n" + clean)
    _feed(fake, stale)
    plan = repl_inject.plan_pane(
        PANE, "auto", busy_fn=_idle_busy(None),
        screen_fn=lambda pane: stale)
    assert plan["refuse"] is False


def test_refused_delivery_raises_blocked_and_touches_nothing(fake):
    _feed(fake, APPROVAL_PANEL)
    with pytest.raises(InjectError) as ei:
        repl_inject.deliver(PANE, "hello", "plain", sleep_fn=lambda s: None,
                            busy_fn=_idle_busy(None),
                            screen_fn=lambda pane: APPROVAL_PANEL)
    assert ei.value.kind == "blocked"
    assert fake.mutating() == []


def test_dry_run_previews_the_scrape_refusal(fake):
    """Dry-run never raises on pane state (same contract as busy/interrupts)."""
    r = repl_inject.deliver(PANE, "hello", "plain", dry_run=True,
                            sleep_fn=lambda s: None,
                            busy_fn=_idle_busy(None),
                            screen_fn=lambda pane: APPROVAL_PANEL)
    assert r["refuse"] is True and r["dry_run"] is True


def test_clean_pane_delivers_with_the_normal_wire(fake):
    r = repl_inject.deliver(PANE, "hello", "plain",
                            sleep_fn=lambda s: None,
                            busy_fn=_idle_busy(None),
                            screen_fn=lambda pane: fixture("idle_clean.txt"))
    assert r["sent_text"] == "hello"
    verbs = [c[0] for c in fake.calls if c[0][:1] == ("send-keys",)]
    assert ("send-keys", "-t", "%1", "Enter") in verbs


def test_a_7501_answer_beats_the_scrape(fake):
    """When a mirror DOES answer, the scrape is not consulted at all."""
    seen = []

    def screen_fn(pane):
        seen.append(pane)
        return APPROVAL_PANEL

    plan = repl_inject.plan_pane(
        PANE, "auto", busy_fn=_idle_busy(None),
        state_fn=lambda pid, tgt: "idle", screen_fn=screen_fn)
    assert plan["program_state"] == "idle"
    assert plan["refuse"] is False
    assert seen == []          # mirror answered -> no scrape capture


def test_raising_scrape_fails_open_in_the_gate(fake):
    def boom(pane):
        raise RuntimeError("tmux died")
    plan = repl_inject.plan_pane(PANE, "auto", busy_fn=_idle_busy(None),
                                screen_fn=boom)
    assert plan["program_state"] is None
    assert plan["refuse"] is False


def test_scrape_capture_cost_is_one_read_per_plan(fake):
    """The gate costs exactly ONE capture-pane read; no mutation, no ps."""
    _feed(fake, fixture("idle_clean.txt"))
    repl_inject.plan_pane(PANE, "auto", busy_fn=_idle_busy(None),
                          screen_fn=lambda pane: fixture("idle_clean.txt"))
    assert fake.mutating() == []
    assert [c for c in fake.calls if c[0][:1] == ("capture-pane",)] == []
    # (screen_fn overrode the seam — the production shape is pinned by
    # test_read_screen_state_captures_the_reviewer_pinned_shape above.)
